#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Extrator4Iped (IPED -> Gemini Notebook)

Le um caso (ou varios casos) processado pelo IPED/IPEDIAR e gera lotes .txt
numerados por ORIGEM (CHATS_GRUPOS_WHATSAPP_001.txt, CHATS_INDIVIDUAIS_SIGNAL_001.txt, PDF_001.txt,
IMAGENS_OCR_001.txt, LOCALIZACOES_001.txt...) para carga manual no Gemini Notebook.
Cada conversa entra separada, com o seu nome, em ordem alfabetica.

Fontes de texto (tudo lido do proprio caso, na estacao local):
  - texto extraido dos itens: motor do proprio IPED (iped-webapi.jar do caso),
    iniciado em segundo plano somente em 127.0.0.1 e encerrado ao fechar;
  - OCR de imagens e PDFs digitalizados: <caso>/iped/text/ocr-results.db;
  - transcricoes de audio: <caso>/iped/text/transcriptions.db.
Chats sao convertidos para texto linha a linha, com o OCR das imagens e a
transcricao dos audios anexados inseridos na propria conversa.

Sem internet. Apenas leitura (GET) no motor do IPED; bancos de cache abertos
somente leitura.

Uso:
  interface grafica:  Extrator4Iped.exe   (ou python iped2notebook.py)
  linha de comando:   python iped2notebook.py --origem <caso> --destino <pasta>
                      [--grupos CHATS,PDF,...] [--max-palavras 400000]
"""

import argparse
import atexit
import concurrent.futures
import csv
import datetime
import getpass
import hashlib
import html as htmllib
import http.client
import json
import os
import platform
import queue
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

VERSAO = "1.2"
NOME_APP = "Extrator4Iped"
# Limite do Gemini Notebook por fonte: 500.000 palavras ou 200 MB (out/2026).
# Os lotes ficam abaixo disso, com margem (a contagem de palavras do Google pode diferir): as palavras sao
# contadas separando tambem na pontuacao (palavras_notebook) e cada lote tem no maximo 2,5 milhoes de
# caracteres - tabelas densas, sem espacos (listas de arquivos, URLs, dados de PDF), eram recusadas.
LIMITE_PALAVRAS_GEMINI = 500000
# Palavras por lote: escolhidas em Configuracoes (padrao 200.000; de 100.000 a 500.000)
PALAVRAS_LOTE_PADRAO = 200000
PALAVRAS_LOTE_MIN = 100000
PALAVRAS_LOTE_MAX = 500000
LOTE_MAX_CARACTERES = 2500000
LOTE_MAX_BYTES = 190 * 1024 * 1024
PASTA_CONTROLE = "controle_da_extracao"


class SemItensParaExportar(ValueError):
    """O caso nao tem itens nas origens de lote marcadas (a pasta de saida nao e criada)."""


HOSTS_LOCAIS = {"127.0.0.1", "localhost", "::1"}

# ============================================================================
# Utilidades
# ============================================================================

def duracao(segundos):
    """'45 segundos', '1 minuto e 5 segundos', '18 minutos e 52 segundos', '1 h 03 min 10 s'."""
    segundos = int(round(segundos))
    h, resto = divmod(segundos, 3600)
    m, s = divmod(resto, 60)
    if h:
        return f"{h} h {m:02d} min {s:02d} s"
    if m:
        return f"{m} minuto{'s' if m > 1 else ''} e {s} segundo{'s' if s != 1 else ''}"
    return f"{s} segundo{'s' if s != 1 else ''}"


def agora():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def contar_palavras(texto):
    return len(texto.split())


def limitar_palavras_lote(v):
    """Palavras por lote dentro da faixa aceita (100.000 a 500.000); valor invalido -> padrao (200.000)."""
    try:
        v = int(str(v).replace(".", "").replace(" ", ""))
    except (TypeError, ValueError):
        return PALAVRAS_LOTE_PADRAO
    return max(PALAVRAS_LOTE_MIN, min(PALAVRAS_LOTE_MAX, v))


_RE_PALAVRA_NB = re.compile(r"\w+")


def palavras_notebook(texto):
    """Palavras para o limite do Gemini Notebook: separa nos espacos e tambem na pontuacao
    ("a|b|c", "pasta/arquivo.jpg" e "1.234,56" valem varias). Usada so para cortar os lotes."""
    n = len(texto.split())
    return max(n, sum(1 for _ in _RE_PALAVRA_NB.finditer(texto))) if texto else 0


def sha256_texto(texto):
    return hashlib.sha256(texto.encode("utf-8", errors="replace")).hexdigest()


def sha256_arquivo(caminho):
    h = hashlib.sha256()
    with open(caminho, "rb") as f:
        for bloco in iter(lambda: f.read(1024 * 1024), b""):
            h.update(bloco)
    return h.hexdigest()


_RE_INVISIVEIS = re.compile("[­​-‏‪-‮⁠-⁤﻿]")
_RE_ESPACOS_ESPECIAIS = re.compile("[ -   　]")


def limpar_texto(texto):
    texto = (texto or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    # caracteres invisiveis de formatacao (largura zero, hifen suave, marcas de direcao)
    texto = _RE_INVISIVEIS.sub("", texto)
    texto = _RE_ESPACOS_ESPECIAIS.sub(" ", texto).replace(" ", "\n").replace(" ", "\n")
    texto = re.sub(r"[ \t\f\v ]+", " ", texto)
    texto = re.sub(r" *\n *", "\n", texto)
    texto = re.sub(r"\n{3,}", "\n\n", texto)
    return texto.strip()


def dividir_texto(texto, max_pal, max_car):
    """Divide um item grande em partes que caibam num lote (palavras do Gemini Notebook e caracteres).
    Corta entre linhas; uma linha que sozinha nao cabe e cortada entre palavras e uma "palavra" gigante
    (dados sem espacos) no meio. Nada e descartado: juntar as partes devolve o texto (salvo os espacos
    onde houve corte)."""
    max_pal, max_car = max(1000, int(max_pal)), max(10000, int(max_car))
    fatia = min(max_pal, max_car)          # fatia de "palavra" gigante: cabe nos dois limites
    partes, atual, n_pal, n_car = [], [], 0, 0

    def fechar():
        nonlocal atual, n_pal, n_car
        if atual:
            partes.append("\n".join(atual))
        atual, n_pal, n_car = [], 0, 0

    def cortar_linha(linha):
        out, cur, cp, cc = [], [], 0, 0
        for w in linha.split():
            pedacos = [w] if len(w) <= fatia else [w[i:i + fatia] for i in range(0, len(w), fatia)]
            for pd in pedacos:
                wp, wc = palavras_notebook(pd), len(pd) + 1
                if cur and (cp + wp > max_pal or cc + wc > max_car):
                    out.append(" ".join(cur))
                    cur, cp, cc = [], 0, 0
                cur.append(pd)
                cp += wp
                cc += wc
        if cur:
            out.append(" ".join(cur))
        return out

    for linha in texto.splitlines():
        lc = len(linha) + 1
        lp = palavras_notebook(linha) if lc > 1 else 0
        if lp > max_pal or lc > max_car:
            fechar()
            partes.extend(cortar_linha(linha))
            continue
        if atual and (n_pal + lp > max_pal or n_car + lc > max_car):
            fechar()
        atual.append(linha)
        n_pal += lp
        n_car += lc
    fechar()
    return partes or [""]


def prop(props, *chaves):
    for c in chaves:
        v = props.get(c)
        if isinstance(v, list):
            v = next((x for x in v if x not in (None, "")), None)
        if v not in (None, ""):
            return str(v)
    return ""


def caminho_recurso(nome):
    """Arquivo que acompanha o programa (dentro do .exe gerado pelo PyInstaller ou ao lado do .py)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, nome)


def pasta_config():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    p = os.path.join(base, NOME_APP)
    os.makedirs(p, exist_ok=True)
    return p


def carregar_config():
    try:
        with open(os.path.join(pasta_config(), "config.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def salvar_config(cfg):
    try:
        with open(os.path.join(pasta_config(), "config.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


PADRAO = {"palavras_lote": PALAVRAS_LOTE_PADRAO, "max_palavras": PALAVRAS_LOTE_PADRAO, "min_caracteres": 20, "min_ocr": 10, "deduplicar": True,
          "incluir_props": True, "memoria": "4G", "pasta_iped": "", "limite_fontes": 300,
          "consulta": "", "marcador": "", "descartar_chats_vazios": True}

# ============================================================================
# Categorias do IPED -> grupos de lote (origem)
# ============================================================================

GRUPOS = [
    # codigo,          rotulo,                                   marcado por padrao
    ("CHATS_GRUPOS",   "Chats em grupo (WhatsApp, Skype...)",    True),
    ("CHATS_INDIVIDUAIS", "Chats individuais e SMS",             True),
    ("CHATS_STATUS",   "Status do WhatsApp (publicações)",       True),
    ("EMAILS",         "E-mails",                                True),
    ("PDF",            "PDF (texto + OCR de digitalizados)",     True),
    ("DOCUMENTOS",     "Documentos de texto e apresentações",    True),
    ("PLANILHAS",      "Planilhas",                              True),
    ("IMAGENS_OCR",    "Imagens e documentos digitalizados (OCR)", True),
    ("AUDIOS",         "Áudios e vídeos (transcrição)",          True),
    ("LOCALIZACOES",   "Localizações",                           True),
    ("CONTATOS",       "Contatos e contas de usuário",           True),
    ("CHAMADAS",       "Chamadas",                               True),
    ("NOTIFICACOES",   "Notificações (WhatsApp e outros apps)",  True),
    ("REDES_SOCIAIS",  "Atividades em redes sociais",            True),
    ("EVENTOS",        "Eventos e conexões do dispositivo",      True),
    ("FINANCEIRO",     "Financeiro",                             True),
    ("NAVEGACAO",      "Navegação e buscas na internet",         False),
    ("AGENDA_NOTAS",   "Agenda e notas",                         False),
]
ROTULO_GRUPO = {g[0]: g[1] for g in GRUPOS}
# As categorias de chat do IPED entram no grupo interno "CHATS", repartido por conversa em
# grupos, individuais e status (cada conversa e um item, identificado pelo nome)
GRUPOS_CHAT = ("CHATS_GRUPOS", "CHATS_INDIVIDUAIS", "CHATS_STATUS")
ALIAS_GRUPOS = {"CHATS": GRUPOS_CHAT}
# Na geracao, cada grupo de chat e repartido por aplicativo: CHATS_GRUPOS_WHATSAPP_001.txt,
# CHATS_INDIVIDUAIS_INSTAGRAM_001.txt... (conversas do relatorio Cellebrite vao junto com o app)
APPS_ORDEM = ("WHATSAPP", "WHATSAPP_BUSINESS", "TELEGRAM", "SIGNAL", "INSTAGRAM", "FACEBOOK_MESSENGER",
              "FACEBOOK", "SKYPE", "TIKTOK", "DISCORD", "SNAPCHAT", "THREEMA", "WICKR", "LINE", "VIBER",
              "SMS", "MMS", "OUTROS_CHATS")
_ROTULO_CHAT = {"CHATS_GRUPOS": "Chats em grupo", "CHATS_INDIVIDUAIS": "Chats individuais",
                "CHATS_STATUS": "Status (publicacoes)"}
_NOME_APP_SLUG = {}
# nomes do mesmo aplicativo no IPED e no relatorio Cellebrite (WhatsApp clonado, ex. Parallel Space, fica a parte)
_APP_ALIAS = {"native messages": "SMS", "messages": "SMS", "imessage": "SMS", "sms messages": "SMS",
              "signal private messenger": "Signal", "telegram messenger": "Telegram",
              "instagram direct": "Instagram", "messenger": "Facebook Messenger", "skype for business": "Skype"}


def app_base(app):
    """Aplicativo sem a marca de origem: 'WhatsApp (relatorio Cellebrite)' -> 'WhatsApp'."""
    return re.sub(r"(?i)\s*\(relat[oó]rio cellebrite\)\s*$", "", app or "").strip() or "Chat"


def subgrupo_chat(tipo, app):
    import unicodedata
    base = app_base(app)
    base = _APP_ALIAS.get(base.casefold(), base)
    slug =unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode().upper()
    slug = re.sub(r"[^A-Z0-9]+", "_", slug).strip("_") or "CHAT"
    _NOME_APP_SLUG.setdefault(slug, base)
    return f"{tipo}_{slug}"


def arq_exemplo(cod):
    return f"{cod}_<APP>_001.txt" if cod in GRUPOS_CHAT else f"{cod}_001.txt"


def grupo_base(g):
    for b in GRUPOS_CHAT:
        if g.startswith(b + "_"):
            return b
    return g


class _PorGrupo(dict):
    """Rotulo/ordem que tambem atendem os subgrupos de chat por aplicativo."""
    def __init__(self, dados, tipo):
        super().__init__(dados)
        self.tipo = tipo

    def get(self, g, padrao=None):
        if dict.__contains__(self, g) or grupo_base(g) == g:
            return dict.get(self, g, padrao)
        b = grupo_base(g)
        slug = g[len(b) + 1:]
        if self.tipo == "rotulo":
            return f"{_ROTULO_CHAT[b]} - {_NOME_APP_SLUG.get(slug, slug.replace('_', ' ').title())}"
        pos = APPS_ORDEM.index(slug) + 1 if slug in APPS_ORDEM else 500
        return dict.get(self, b, 99) + pos / 1000


ROTULO_GRUPO = _PorGrupo(ROTULO_GRUPO, "rotulo")
ORDEM_GRUPO = _PorGrupo({g[0]: i for i, g in enumerate(GRUPOS)}, "ordem")
GRUPOS_ESTRUTURADOS = {"LOCALIZACOES", "CONTATOS", "CHAMADAS", "NOTIFICACOES", "EVENTOS", "REDES_SOCIAIS",
                       "FINANCEIRO", "NAVEGACAO", "AGENDA_NOTAS"}

# arquivo de localizacoes exportado pelo MobileMerger junto ao laudo (indexado como "Other Texts")
CAT_MOBILEMERGER = "mobilemerger locations"
NOME_MOBILEMERGER = "location_data.js"
# fotos com GPS (EXIF), localizacoes enviadas em chats e outros itens com coordenadas que ficam em
# categorias que nao sao de localizacao ("Other Images", "Instant Messages"...). O IPED guarda as
# coordenadas em common:geo:locations ("lat;lon"). Cada um vira tambem um registro de LOCALIZACOES,
# com chave virtual (fonte, id, MARCA_GPS); o item continua na sua origem (ex.: IMAGENS_OCR).
CAT_GPS = "itens com gps"
MARCA_GPS = "gps"
CONSULTA_GPS = r"common\:geo\:locations:*"
# conversas lidas da secao "Redes Sociais" de relatorios PDF (anexo de laudo) - chave virtual
# (fonte, id do PDF, MARCA_PDF, n); o PDF continua no grupo PDF
CAT_PDF_CHATS = "chats do relatorio pdf"
MARCA_PDF = "pdf"

MAPA_CATEGORIA = {
    "CHATS": ["chats", "whatsapp", "threema", "messenger", "skype", "telegram", "jabber",
              "facebook", "instagram", "signal", "snapchat", "tiktok", "viber", "discord",
              "others chats", "other chats", "zangi", "wickr", "line",
              "sms messages", "mms messages", "sms", "mms", CAT_PDF_CHATS],
    "EMAILS": ["emails", "mailboxes", "email attachments", "appointments", "win10 mail info",
               "emails and mailboxes"],
    "PDF": ["pdf documents", "pdf bills of exchange"],
    "DOCUMENTOS": ["rtf documents", "html documents", "text documents", "other documents",
                   "presentations", "documents", "plain texts", "word documents"],
    "PLANILHAS": ["spreadsheets"],
    "IMAGENS_OCR": ["scanned documents", "images", "other images", "temporary internet images",
                    "images in system folders", "camera images", "screenshots"],
    "AUDIOS": ["audios", "recordings", "videos", "other videos", "voice notes"],
    "LOCALIZACOES": ["locations", "georeferenced files", "journeys", "cell towers",
                     "wireless networks", "gps locations", CAT_MOBILEMERGER, CAT_GPS],
    "CONTATOS": ["contacts", "shared contacts", "user accounts"],
    "CHAMADAS": ["calls", "phone calls", "whatsapp calls", "telegram calls", "signal calls",
                 "facebook calls", "discord calls", "threema calls", "other calls"],
    "FINANCEIRO": ["transfers of funds", "financial accounts", "credit cards",
                   "open financial exchange", "mobile cards"],
    "NAVEGACAO": ["internet history", "internet history entries", "web bookmarks", "searches",
                  "cookies", "file downloads", "file uploads", "chrome cache"],
    "NOTIFICACOES": ["notifications"],
    "REDES_SOCIAIS": ["social media activities", "social media", "posts", "social network activities"],
    "EVENTOS": ["device events", "power events", "device connectivity", "bluetooth devices",
                "recognized devices"],
    "AGENDA_NOTAS": ["calendar", "notes"],
}
_CAT_PARA_GRUPO = {c: g for g, cats in MAPA_CATEGORIA.items() for c in cats}

# Categorias que nunca entram nos lotes: sem texto util, ruido de sistema, ou mensagens
# instantaneas avulsas (cada uma ja aparece dentro do chat ao qual pertence)
CATEGORIAS_IGNORADAS = {"folders", "empty files", "programs and libraries", "compressed archives",
                        "rfb program files", "fonts", "virtual disks", "disk images",
                        "file system", "unallocated", "volume shadow copies", "carved files",
                        "other texts", "xml files", "temporary internet texts",
                        "texts in system folders", "databases", "other files",
                        "apple configuration files", "windows registry",
                        "instant messages", "chat activities", "message attachments",
                        "instant messages artifacts"}

# Palavras-chave (categorias localizadas ou novas)
_REGRAS = [
    ("CHAMADAS", ("call", "chamada", "ligac")),
    ("CHATS", ("chat", "whatsapp", "telegram", "conversa")),
    ("CHATS", ("sms", "mms")),
    ("EMAILS", ("email", "e-mail", "mail")),
    ("PDF", ("pdf",)),
    ("IMAGENS_OCR", ("image", "imagem", "imagens", "digitaliz", "scanned")),
    ("AUDIOS", ("audio", "grava", "video")),
    ("LOCALIZACOES", ("locat", "localiza", "georef", "gps", "cell tower", "erb")),
    ("CONTATOS", ("contact", "contato", "account", "conta de usu")),
    ("FINANCEIRO", ("financ", "bank", "banc", "credit", "pix", "transfer", "tax", "irpf", "receita")),
    ("PLANILHAS", ("spreadsheet", "planilha")),
    ("DOCUMENTOS", ("document", "rtf", "html", "apresenta")),
    ("NAVEGACAO", ("internet", "browser", "naveg", "cookie", "download", "search", "pesquis")),
    ("NOTIFICACOES", ("notific",)),
    ("EVENTOS", ("device event", "power event", "device connect", "bluetooth", "recognized device")),
    ("AGENDA_NOTAS", ("calendar", "agenda", "note", "nota")),
]


def grupo_de(categoria):
    c = (categoria or "").strip().lower()
    if c in CATEGORIAS_IGNORADAS:
        return None
    if c in _CAT_PARA_GRUPO:
        return _CAT_PARA_GRUPO[c]
    for grupo, chaves in _REGRAS:
        if any(k in c for k in chaves):
            return grupo
    return None


# ============================================================================
# Localizacao dos casos IPED a partir da pasta ORIGEM
# ============================================================================

def eh_caso(pasta):
    return os.path.isdir(os.path.join(pasta, "iped", "index"))


def localizar_casos(origem, profundidade=4):
    """Retorna as pastas de caso (que contem iped\\index) dentro de ORIGEM.
    Aceita a pasta do caso, a propria pasta 'iped' ou uma pasta com varios casos."""
    origem = os.path.abspath(origem).rstrip("\\/")
    if os.path.basename(origem).lower() == "iped" and os.path.isdir(os.path.join(origem, "index")):
        return [os.path.dirname(origem)]
    if eh_caso(origem):
        return [origem]
    casos = []
    base = origem.count(os.sep)
    for raiz, dirs, _ in os.walk(origem):
        if raiz.count(os.sep) - base >= profundidade:
            dirs[:] = []
            continue
        if eh_caso(raiz):
            casos.append(raiz)
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d.lower() not in ("iped", "$recycle.bin", "system volume information")]
    return sorted(casos)


# ============================================================================
# Motor do IPED (Web API interna, apenas 127.0.0.1, somente leitura)
# ============================================================================

ADD_OPENS = ["-XX:+IgnoreUnrecognizedVMOptions"] + [
    f"--add-opens=java.base/{p}=ALL-UNNAMED" for p in (
        "java.util", "java.util.concurrent", "java.lang", "java.math", "java.net",
        "java.io", "java.nio", "java.text", "sun.nio.ch")]


class MotorIPED:
    def __init__(self, casos, pasta_iped_instalado="", memoria="4G", log=print):
        self.casos = [os.path.abspath(c).rstrip("\\/") for c in casos]
        self.fontes = {f"c{i + 1}": c for i, c in enumerate(self.casos)}
        self.instalado = pasta_iped_instalado
        self.memoria = memoria
        self.log = log
        self.proc = None
        self.url = None
        self.arquivo_log = None
        self._tmp = None

    @staticmethod
    def _tem_motor(raiz):
        return os.path.isfile(os.path.join(raiz, "lib", "iped-webapi.jar"))

    @staticmethod
    def _versao(raiz):
        """Versao do IPED pela biblioteca iped-engine-<versao>.jar da pasta lib."""
        try:
            for n in os.listdir(os.path.join(raiz, "lib")):
                m = re.fullmatch(r"iped-engine-([\d.]+)\.jar", n)
                if m:
                    return m.group(1)
        except OSError:
            pass
        return ""

    _NAO_DESCER = {"$recycle.bin", "windows", "program files", "program files (x86)", "programdata",
                   "users", "index", "storage", "subitens", "files", "data", "text", "lib", "jre",
                   "neo4j", "htmlreport", "conf", "localization", "scripts", "tools", "help",
                   "models", "python", "log", "plugins", "attachments", "sources", "sqlite", "json"}

    def _procurar_motores(self, versao):
        """Pastas com lib\\iped-webapi.jar da MESMA versao do caso: perto do caso e do programa
        (sobe ate a raiz do disco e desce ate 3 niveis) e em locais comuns de instalacao.
        Instalacoes do IPED vem antes de pastas de outros casos."""
        bases = []
        for inicio in [self.casos[0], os.path.dirname(os.path.abspath(sys.argv[0]))]:
            atual = inicio
            while True:
                if atual not in bases:
                    bases.append(atual)
                pai = os.path.dirname(atual)
                if pai == atual:
                    break
                atual = pai
        for comum in (r"C:\IPED", r"C:\Program Files\IPED", r"D:\IPED",
                      os.path.join(os.path.expanduser("~"), "Desktop")):
            if os.path.isdir(comum) and comum not in bases:
                bases.append(comum)
        achados, vistos = [], set()
        for base in bases:
            fila = [(base, 0)]
            while fila:
                pasta, nivel = fila.pop(0)
                if pasta.lower() in vistos:
                    continue
                vistos.add(pasta.lower())
                if self._tem_motor(pasta) and (not versao or self._versao(pasta) == versao):
                    achados.append(pasta)
                if nivel >= 3:
                    continue
                try:
                    filhos = sorted(os.listdir(pasta))
                except OSError:
                    continue
                for n in filhos:
                    c = os.path.join(pasta, n)
                    if n.lower() not in self._NAO_DESCER and os.path.isdir(c):
                        fila.append((c, nivel + 1))
        # instalacoes (pasta "iped-x.y.z") primeiro; casos de outras investigacoes por ultimo
        achados.sort(key=lambda p: (0 if re.match(r"iped-[\d.]+$", os.path.basename(p), re.I) else 1, p))
        return achados

    def _raiz_libs(self):
        """Retorna (raiz com lib e jre, caminho do iped-webapi.jar)."""
        candidatos = [os.path.join(c, "iped") for c in self.casos]
        if self.instalado:
            candidatos += [self.instalado, os.path.join(self.instalado, "iped")]
        for raiz in candidatos:
            if self._tem_motor(raiz):
                return raiz, os.path.join(raiz, "lib", "iped-webapi.jar")
        caso_iped = os.path.join(self.casos[0], "iped")
        versao = self._versao(caso_iped)
        motores = self._procurar_motores(versao)
        if motores and versao:
            # o caso tem as bibliotecas e o Java: pega emprestado so o iped-webapi.jar da mesma versao
            jar = os.path.join(motores[0], "lib", "iped-webapi.jar")
            self.log(f"O caso (IPED {versao}) nao traz lib\\iped-webapi.jar; usando o de {motores[0]}"
                     " com as demais bibliotecas do proprio caso")
            return caso_iped, jar
        if motores:
            self.log(f"O caso nao traz lib\\iped-webapi.jar; usando o IPED de {motores[0]}")
            return motores[0], os.path.join(motores[0], "lib", "iped-webapi.jar")
        raise FileNotFoundError(
            f"lib\\iped-webapi.jar (motor do IPED{' ' + versao if versao else ''}) nao encontrado no "
            "caso nem em uma instalacao do IPED proxima.\n"
            "Possivel causa: o antivirus removeu o arquivo (verifique a quarentena e crie uma "
            "excecao). Ou informe a pasta do IPED instalado em Configuracoes.")

    def _java(self, raiz):
        exe = "java.exe" if os.name == "nt" else "java"
        candidatos = [os.path.join(raiz, "jre", "bin", exe)]
        candidatos += [os.path.join(c, "iped", "jre", "bin", exe) for c in self.casos]
        if self.instalado:
            candidatos.append(os.path.join(self.instalado, "jre", "bin", exe))
        if os.environ.get("JAVA_HOME"):
            candidatos.append(os.path.join(os.environ["JAVA_HOME"], "bin", exe))
        for c in candidatos:
            if os.path.isfile(c):
                return c
        achado = shutil.which("java")
        if achado:
            return achado
        raise FileNotFoundError("Java nao encontrado (nem no caso, nem no IPED instalado, nem no PATH).")

    # bibliotecas que o iped-webapi.jar exige (Class-Path do manifesto) e que alguns casos/versoes
    # do IPED nao trazem; sem elas o motor encerra com NoClassDefFoundError ...FormDataContentDisposition
    _DEPS_WEBAPI = ("jersey-media-multipart", "mimepull")

    @staticmethod
    def _manifesto_cp(jar):
        import zipfile
        try:
            with zipfile.ZipFile(jar) as z:
                mf = z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
        except Exception:
            return []
        for linha in mf.replace("\r\n", "\n").replace("\n ", "").splitlines():
            if linha.lower().startswith("class-path:"):
                return [urllib.parse.unquote(e) for e in linha.split(":", 1)[1].split()]
        return []

    def _deps_faltantes(self, raiz, webapi):
        """Jars de _DEPS_WEBAPI que nao estao na lib do caso nem ao lado do iped-webapi.jar usado.
        Para cada um devolve (prefixo, nome exigido pelo manifesto ou '')."""
        pastas = {os.path.join(raiz, "lib"), os.path.dirname(webapi)}
        presentes = set()
        for p in pastas:
            try:
                presentes |= {n.lower() for n in os.listdir(p) if n.lower().endswith(".jar")}
            except OSError:
                pass
        exigidos = {os.path.basename(e).lower(): os.path.basename(e) for e in self._manifesto_cp(webapi)}
        faltam = []
        for pref in self._DEPS_WEBAPI:
            if any(n.startswith(pref + "-") for n in presentes):
                continue
            nome = next((v for k, v in exigidos.items() if k.startswith(pref + "-")), "")
            faltam.append((pref, nome))
        return faltam

    def _completar_deps(self, raiz, webapi):
        """Acha as bibliotecas faltantes em outra instalacao do IPED (mesmo arquivo exigido pelo
        manifesto) ou usa as copias que acompanham o programa. Devolve os caminhos para o classpath."""
        faltam = self._deps_faltantes(raiz, webapi)
        if not faltam:
            return []
        self.log("O IPED do caso nao traz " + ", ".join(n or p + "-*.jar" for p, n in faltam)
                 + " (exigido pelo motor iped-webapi); procurando em outra instalacao do IPED...")
        extras, pendentes = [], list(faltam)
        libs = [os.path.join(self.instalado, "lib"), os.path.join(self.instalado, "iped", "lib")] \
            if self.instalado else []
        if pendentes:
            libs += [os.path.join(m, "lib") for m in self._procurar_motores("")]
        for lib in libs:
            for pref, nome in list(pendentes):
                cand = os.path.join(lib, nome) if nome else ""
                if not (cand and os.path.isfile(cand)):
                    try:
                        cand = next((os.path.join(lib, n) for n in sorted(os.listdir(lib), reverse=True)
                                     if n.lower().startswith(pref + "-") and n.lower().endswith(".jar")), "")
                    except OSError:
                        cand = ""
                if cand:
                    extras.append(cand)
                    pendentes.remove((pref, nome))
                    self.log(f"  usando {cand}")
        for pref, nome in list(pendentes):     # copia embutida no programa (versoes do IPED 4.3.1)
            emb = next((os.path.join(caminho_recurso("jars"), n) for n in
                        (os.listdir(caminho_recurso("jars")) if os.path.isdir(caminho_recurso("jars")) else [])
                        if n.lower().startswith(pref + "-")), "")
            if emb:
                destino = os.path.join(self._tmp, os.path.basename(emb))
                shutil.copy2(emb, destino)
                extras.append(destino)
                pendentes.remove((pref, nome))
                self.log(f"  usando a copia que acompanha o {NOME_APP}: {os.path.basename(emb)}")
        if pendentes:
            self.log("  [aviso] nao encontrado: " + ", ".join(n or p for p, n in pendentes))
        return extras

    @staticmethod
    def _porta_livre():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def iniciar(self, timeout=900):
        raiz, webapi = self._raiz_libs()
        java = self._java(raiz)
        porta = self._porta_livre()
        self._tmp = tempfile.mkdtemp(prefix="iped2nlm_")
        arq_fontes = os.path.join(self._tmp, "sources.json")
        with open(arq_fontes, "w", encoding="utf-8") as f:
            json.dump([{"id": k, "path": v} for k, v in self.fontes.items()], f)
        lib = os.path.join(raiz, "lib")
        cp = [webapi, os.path.join(lib, "*")] + self._completar_deps(raiz, webapi)
        for plug in (os.path.join(raiz, "plugins"), os.path.join(os.path.dirname(raiz), "plugins")):
            if os.path.isdir(plug):
                cp.append(os.path.join(plug, "*"))
        cmd = [java, f"-Xmx{self.memoria}", "-Djava.awt.headless=true", "-Dfile.encoding=UTF-8",
               *ADD_OPENS, "-cp", os.pathsep.join(cp), "iped.engine.webapi.Main",
               "--host=127.0.0.1", f"--port={porta}", f"--sources={arq_fontes}"]
        self.arquivo_log = os.path.join(self._tmp, "motor_iped.log")
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        self.log(f"Iniciando motor do IPED ({len(self.casos)} caso(s)) - Java: {java}")
        self._saida = open(self.arquivo_log, "wb")
        self.proc = subprocess.Popen(cmd, cwd=raiz, stdout=self._saida, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, creationflags=flags)
        atexit.register(self.parar)
        self.url = f"http://127.0.0.1:{porta}"
        cli = ClienteIPED(self.url, timeout=5, tentativas=1)
        inicio = time.time()
        while time.time() - inicio < timeout:
            if self.proc.poll() is not None:
                cauda = self.cauda_log()
                m = re.search(r"(?:NoClassDefFoundError|ClassNotFoundException):?\s*([\w./$]+)", cauda)
                dica = (f"Falta uma biblioteca do IPED (classe {m.group(1).replace('/', '.')}) na pasta lib do "
                        "caso. Possiveis causas: o antivirus removeu o arquivo (verifique a quarentena) ou o "
                        "caso foi gerado por uma versao do IPED incompleta. Informe em Configuracoes a pasta "
                        "de um IPED instalado da mesma versao do caso.\n\n") if m else ""
                raise RuntimeError("O motor do IPED encerrou ao abrir o caso.\n" + dica + cauda)
            try:
                cli.fontes()
                self.log(f"Motor do IPED ativo em {self.url} ({time.time() - inicio:.0f}s)")
                return self.url
            except Exception:
                time.sleep(1.0)
        self.parar()
        raise TimeoutError("O motor do IPED nao respondeu a tempo.\n" + self.cauda_log())

    def cauda_log(self, n=25):
        try:
            with open(self.arquivo_log, encoding="utf-8", errors="replace") as f:
                return "".join(f.readlines()[-n:])
        except Exception:
            return ""

    def parar(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
        try:
            self._saida.close()
        except Exception:
            pass
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None


class ClienteIPED:
    """Somente leitura: usa exclusivamente requisicoes GET."""

    def __init__(self, base, timeout=900, tentativas=4):
        u = urllib.parse.urlparse(base)
        if (u.hostname or "").lower() not in HOSTS_LOCAIS:
            raise ValueError("Conexao permitida apenas com 127.0.0.1/localhost.")
        self.base = base.rstrip("/")
        self.host, self.porta = u.hostname, u.port or 80
        self.timeout = timeout
        self.tentativas = tentativas
        # uma conexao persistente (keep-alive) por thread: abrir uma conexao por item esgota as
        # portas do Windows em casos grandes (WinError 10048)
        self._local = threading.local()

    def _conexao(self):
        c = getattr(self._local, "conexao", None)
        if c is None:
            c = http.client.HTTPConnection(self.host, self.porta, timeout=self.timeout)
            self._local.conexao = c
        return c

    def _descartar_conexao(self):
        c = getattr(self._local, "conexao", None)
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
        self._local.conexao = None

    def _get(self, caminho, params=None, bruto=False):
        alvo = caminho + ("?" + urllib.parse.urlencode(params) if params else "")
        erro = None
        for t in range(1, self.tentativas + 1):
            try:
                c = self._conexao()
                c.request("GET", alvo, headers={"Accept": "application/json, text/plain, */*",
                                                 "Connection": "keep-alive"})
                r = c.getresponse()
                raw = r.read()
                if r.status >= 400:
                    raise urllib.error.HTTPError(self.base + alvo, r.status, r.reason, r.headers, None)
                cs = r.headers.get_content_charset() or "utf-8"
                txt = raw.decode(cs, errors="replace")
                return txt if bruto else json.loads(txt)
            except urllib.error.HTTPError as e:
                if e.code in (400, 404, 405, 500):
                    raise
                erro = e
            except (http.client.HTTPException, OSError) as e:
                # conexao encerrada pelo motor ou falha de rede local: reabre e tenta de novo
                self._descartar_conexao()
                erro = e
            if t < self.tentativas:
                time.sleep(2 * t)
        raise erro

    @staticmethod
    def _chaves(res):
        """[(fonte, id)] a partir da resposta do /search ou /bookmarks/{x}."""
        out = []
        for grp in (res or {}).get("data", []) if isinstance(res, dict) else []:
            src = str(grp.get("source"))
            out.extend((src, int(i)) for i in grp.get("ids", []))
        return out

    def fontes(self):
        return self._get("/sources")

    def categorias(self):
        return self._get("/categories").get("data", [])

    def buscar(self, consulta):
        return self._chaves(self._get("/search", {"q": consulta}))

    def chaves_categoria(self, cat):
        esc = cat.replace("\\", "\\\\").replace('"', '\\"')
        return self.buscar(f'category:"{esc}"')

    def marcadores(self):
        return self._get("/bookmarks").get("data", [])

    def chaves_marcador(self, nome):
        return self._chaves(self._get("/bookmarks/" + urllib.parse.quote(nome, safe="")))

    def propriedades(self, chave):
        src, i = chave[0], chave[1]
        return self._get(f"/sources/{src}/docs/{i}").get("properties") or {}

    def texto(self, chave):
        src, i = chave
        return self._get(f"/sources/{src}/docs/{i}/text", bruto=True)

    def conteudo(self, chave):
        """Bytes originais do item (usado para ler bancos que o IPED nao conseguiu decodificar)."""
        src, i = chave[0], chave[1]
        for t in range(1, self.tentativas + 1):
            c = self._conexao()
            try:
                c.request("GET", f"/sources/{src}/docs/{i}/content", headers={"Connection": "keep-alive"})
                r = c.getresponse()
                dados = r.read()
                break
            except (http.client.HTTPException, OSError):
                self._descartar_conexao()
                if t == self.tentativas:
                    raise
                time.sleep(2 * t)
        if r.status >= 400:
            raise urllib.error.HTTPError(self.base, r.status, r.reason, r.headers, None)
        return dados


# ============================================================================
# Relevancia do OCR
# ============================================================================

# Dados curtos que importam mesmo abaixo do minimo de caracteres de OCR
_RE_DADO_RELEVANTE = re.compile(
    r"(?:\+?55\s?)?\(?\d{2}\)?\s?9?\d{4}[-\s.]?\d{4}"            # telefone
    r"|\d{3}\.?\d{3}\.?\d{3}-?\d{2}"                              # CPF
    r"|\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}"                       # CNPJ
    r"|\b[A-Z]{3}-?\d[A-Z0-9]\d{2}\b"                             # placa (antiga e Mercosul)
    r"|R\$\s?\d"                                                  # valor em reais
    r"|[\w.+-]+@[\w-]+\.[\w.]+"                                   # e-mail
    r"|\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")  # chave PIX aleatoria


def ocr_relevante(texto, minimo):
    """OCR entra no lote se tiver o minimo de caracteres ou contiver telefone, CPF,
    CNPJ, placa, valor em R$, e-mail ou chave PIX aleatoria."""
    texto = (texto or "").strip()
    return bool(texto) and (len(texto) >= minimo or bool(_RE_DADO_RELEVANTE.search(texto)))


# ============================================================================
# Caches do IPED (OCR e transcricao) - somente leitura
# ============================================================================

class CacheTextoIPED:
    def __init__(self, caso):
        self._lock = threading.Lock()
        texto = os.path.join(caso, "iped", "text")
        self.ocr = self._abrir(os.path.join(texto, "ocr-results.db"))
        self.trans = self._abrir(os.path.join(texto, "transcriptions.db"))

    @staticmethod
    def _abrir(caminho):
        if not os.path.isfile(caminho):
            return None
        uri = "file:" + urllib.request.pathname2url(os.path.abspath(caminho)) + "?mode=ro&immutable=1"
        try:
            return sqlite3.connect(uri, uri=True, check_same_thread=False)
        except sqlite3.Error:
            return None

    def texto_ocr(self, hash_item):
        if not self.ocr or not hash_item:
            return ""
        with self._lock:
            for h in dict.fromkeys((hash_item.upper(), hash_item.lower())):
                linhas = self.ocr.execute(
                    "SELECT id, text FROM ocr WHERE id >= ? AND id < ? ORDER BY id", (h, h + "~")).fetchall()
                if linhas:
                    def ordem(l):
                        m = re.search(r"-child-(\d+)$", l[0])
                        return int(m.group(1)) if m else -1
                    return "\n\n".join((t or "").strip() for _, t in sorted(linhas, key=ordem) if t)
        return ""

    def transcricao(self, hash_item):
        if not self.trans or not hash_item:
            return ""
        with self._lock:
            for h in dict.fromkeys((hash_item.upper(), hash_item.lower())):
                l = self.trans.execute("SELECT text, score FROM transcriptions WHERE id = ?", (h,)).fetchone()
                if l and (l[0] or "").strip():
                    return l[0].strip()
        return ""

    def resumo(self):
        def n(con, tab):
            try:
                return con.execute(f"SELECT COUNT(*) FROM {tab} WHERE length(trim(text)) > 0"
                                   ).fetchone()[0] if con else 0
            except Exception:
                return 0
        return n(self.ocr, "ocr"), n(self.trans, "transcriptions")


# ============================================================================
# Conversao de HTML (chats do IPED e documentos HTML) para texto
# ============================================================================

_RE_B64 = re.compile(r"data:[a-zA-Z0-9/+.-]+;base64,[A-Za-z0-9+/=\s]*")


def html_para_texto(h):
    h = _RE_B64.sub("", h or "")
    h = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h\d>", "\n", h)
    h = re.sub(r"(?i)</t[dh]>", " | ", h)
    h = re.sub(r"(?s)<[^>]+>", "", h)
    return limpar_texto(htmllib.unescape(h))


def parece_html(t):
    ini = (t or "").lstrip()[:300].lower()
    return ini.startswith(("<!doctype html", "<html")) or "<html" in ini


def _emoji(classe):
    m = re.fullmatch(r"e([0-9a-f]{4,6})", classe or "")
    if m:
        try:
            return chr(int(m.group(1), 16))
        except ValueError:
            pass
    return ""


_TIPO_ANEXO = {"openimage": "IMAGEM", "openaudio": "AUDIO", "openvideo": "VIDEO",
               "openfile": "ARQUIVO", "openother": "ARQUIVO"}
_SISTEMA_RUIDO = ("criptografia de ponta a ponta", "end-to-end encrypted")


def chat_html_para_texto(h, cache, min_ocr=10):
    """Converte o HTML de chat gerado pelo IPED (WhatsApp, Telegram etc.) em texto
    cronologico; insere OCR das imagens e transcricao dos audios anexados.
    Retorna (texto, participantes, n_mensagens, n_ocr, n_transcricoes)."""
    h = _RE_B64.sub("", h or "")
    i = h.find('id="conversation"')
    corpo = h[i:] if i >= 0 else h
    # IPED 4.3: <div class="linha">; IPED 4.4 e chats do UFED: <div id="..." class="linha">
    blocos = re.split(r'<div\b[^>]*\bclass="linha"', corpo)[1:]
    if not blocos:
        return html_para_texto(h), [], 0, 0, 0
    linhas, nomes = [], {}
    n_msg = n_ocr = n_tr = 0
    for b in blocos:
        b = re.split(r'<input type="hidden" id="frag|<div class="modal"|<div id="lastmsg"', b)[0]
        b = b.split(">", 1)[1] if ">" in b else b
        d = re.match(r'\s*<div class="date">(.*?)</div>', b, re.S)
        if d:
            linhas.append(f"\n=== {html_para_texto(d.group(1))} ===")
            continue
        hora = re.search(r'<span class="time">(?:\s*<img[^>]*>)?\s*([^<]+)', b)
        hora = hora.group(1).strip() if hora else ""
        if 'class="systemmessage"' in b:
            t = html_para_texto(re.sub(r'<span class="time">.*?</span>', "", b, flags=re.S))
            if t and not any(r in t.lower() for r in _SISTEMA_RUIDO):
                linhas.append(f"[{hora}] [SISTEMA] {t}")
            continue
        nome = re.search(r'<span class="name">(.*?)</span>', b, re.S)
        nome = html_para_texto(nome.group(1)) if nome else ""
        if nome:
            nomes[nome] = nomes.get(nome, 0) + 1

        # anexos (MD5 no atributo name do checkbox; tipo e arquivo no href)
        anexos = []
        for m in re.finditer(r'<input class="check"[^>]*name="([0-9A-Fa-f]{32})"[^>]*>\s*'
                             r'<a [^>]*?href="javascript:(\w+)\(([^"]*)\)"', b, re.S):
            md5, func, args = m.group(1), m.group(2).lower(), htmllib.unescape(m.group(3))
            caminhos = re.findall(r"'([^']*)'", args)
            arquivo = os.path.basename(urllib.parse.unquote(caminhos[-1])) if caminhos else ""
            anexos.append((_TIPO_ANEXO.get(func, "ARQUIVO"), arquivo, md5))
        tem_transc_inline = "Transcri" in b and "autom" in b
        recuperada = 'class="recovered"' in b or "trashIcon" in b

        c = b
        c = re.sub(r'<span class="name">.*?</span>', "", c, flags=re.S)
        c = re.sub(r'<span class="time">.*?</span>', "", c, flags=re.S)
        c = re.sub(r'<span class="fwd">.*?</span>', "[Encaminhada] ", c, flags=re.S)
        c = re.sub(r'(?s)<input class="check".*?</a>', "", c)
        c = re.sub(r'<div class="(audio|image|video)Img[^"]*"[^>]*>',
                   lambda m: {"audio": "[audio] ", "image": "[imagem] ", "video": "[video] "}[m.group(1)], c)
        c = re.sub(r'<div class="attachImg"[^>]*>', "[anexo] ", c)
        c = re.sub(r'<img class="(e[0-9a-f]{4,6})"[^>]*>', lambda m: _emoji(m.group(1)), c)
        # mensagem apagada e transcricao inline usam <i>; no restante, <i>/<b>/<s> sao a
        # formatacao do WhatsApp (_italico_, *negrito*, ~riscado~) e voltam a forma original
        c = re.sub(r'(?s)<i>\s*<img class="del"[^>]*>(.*?)</i>', r"[\1]", c)
        c = re.sub(r'(?s)(Transcri\w+ autom\w+[^<]*)<i>(.*?)</i>', r"\1\2", c)
        c = re.sub(r'(?i)</?i>', "_", c)
        c = re.sub(r'(?i)</?b>', "*", c)
        c = re.sub(r'(?i)</?(?:s|strike)>', "~", c)
        texto = re.sub(r"\s+", " ", html_para_texto(c)).strip()

        extras = []
        for tipo, arquivo, md5 in anexos:
            extras.append(f"    <{tipo}: {arquivo or md5} | MD5 {md5}>")
            if tipo in ("IMAGEM", "ARQUIVO"):
                ocr = limpar_texto(cache.texto_ocr(md5))
                if ocr_relevante(ocr, min_ocr):
                    n_ocr += 1
                    extras.append("    [OCR da imagem] " + re.sub(r"\s*\n\s*", " / ", ocr))
            if tipo in ("AUDIO", "VIDEO") and not tem_transc_inline:
                tr = limpar_texto(cache.transcricao(md5))
                if tr:
                    n_tr += 1
                    extras.append("    [Transcricao do audio] " + re.sub(r"\s+", " ", tr))
        if tem_transc_inline:
            n_tr += 1
        if not texto and not extras:
            continue
        n_msg += 1
        if recuperada:
            texto = "[apagada, recuperada] " + texto
        linhas.append(f"[{hora}] {nome or '?'}: {texto}".rstrip())
        linhas.extend(extras)
    participantes = sorted(nomes, key=lambda x: -nomes[x])
    return "\n".join(linhas).strip(), participantes, n_msg, n_ocr, n_tr


# ============================================================================
# Conversas: grupo x individual x status, nome e aplicativo
# ============================================================================

# subitens que o IPED gera ao decodificar o Skype: cada mensagem/contato/arquivo ja aparece
# dentro da conversa (ou no grupo de contatos), entao nao viram itens proprios nos chats
_CT_SKYPE_AVULSO = re.compile(r"x-skype-(message|contact|filetransfer|account)", re.I)
_RE_PREFIXO_CHAT = re.compile(r"^\s*([\w .+-]+?)\s+(chat|group|grupo|conversation|conversa|status)\s+-\s+", re.I)


def tipo_conversa(props):
    """CHATS_GRUPOS, CHATS_INDIVIDUAIS, CHATS_STATUS, ou None (subitem avulso de mensagem)."""
    ct = prop(props, "contentType").lower()
    if _CT_SKYPE_AVULSO.search(ct):
        return None
    nome = prop(props, "name")
    if re.match(r"(?i)\s*whatsapp status\b", nome) or "status" in ct:
        return "CHATS_STATUS"
    chat_id = (prop(props, "html:chatId") or prop(props, "ufed:ChatId")).lower()
    part = props.get("Communication:Participants") or []
    part = part if isinstance(part, list) else [part]
    try:   # conversas do relatorio UFED (Cellebrite): tipo e quantidade de participantes
        n_ufed = int(prop(props, "Conversation:Participants:count") or 0)
    except ValueError:
        n_ufed = 0
    tipo_ufed = (prop(props, "Conversation:Type") + " " + prop(props, "ufed:ChatType")).lower()
    if (prop(props, "html:GroupID") or chat_id.endswith(("@g.us", "@thread.skype", "@thread.v2"))
            or chat_id.startswith("19:") or len(part) > 2 or n_ufed > 2 or "group" in tipo_ufed
            or prop(props, "Communication:isGroup", "ufed:IsGroup").lower() == "true"):
        return "CHATS_GRUPOS"
    return "CHATS_INDIVIDUAIS"


def conversa_vazia(props):
    """True quando o IPED/UFED informa que a conversa nao tem mensagens."""
    if prop(props, "Communication:isEmpty").lower() == "true":
        return True
    return prop(props, "Conversation:messagesCount") in ("0",)


def id_conversa(props):
    """Identificador da conversa no aplicativo (une itens que o IPED repartiu)."""
    return prop(props, "html:chatId") or prop(props, "ufed:ChatId") or prop(props, "Conversation:id")


_RE_SUFIXO_CONTAGEM = re.compile(r"\s*\[S:\d+ R:\d+\]\s*$")   # IPED 4.4: enviadas/recebidas


def nome_conversa(props, categoria=""):
    """(aplicativo, nome da conversa) a partir do nome que o IPED da ao chat."""
    nome = _RE_SUFIXO_CONTAGEM.sub("", prop(props, "name").strip())
    fonte = prop(props, "ufed:Source").strip()
    m = _RE_PREFIXO_CHAT.match(nome)
    if m:
        app, nome = m.group(1).strip(), nome[m.end():].strip() or nome
    else:
        app = (categoria or "").strip()
        app = {"sms messages": "SMS", "mms messages": "MMS", "others chats": "Outros chats",
               "tiktok": "TikTok"}.get(app.lower(), app.title())
        # chats do UFED: "<Aplicativo> - <conversa>"
        for pref in filter(None, (fonte, app)):
            if nome.lower().startswith(pref.lower() + " - "):
                nome = nome[len(pref) + 3:].strip() or nome
                break
    if prop(props, "contentType").lower().startswith("application/x-ufed-chat"):
        app = (fonte or app) + " (relatorio Cellebrite)"
    elif fonte and app in ("Outros chats", "Chat"):
        app = fonte
    return app or "Chat", nome


def cabecalho_conversa(nome, tipo, app, n_part=0):
    rot = {"CHATS_GRUPOS": "Grupo", "CHATS_INDIVIDUAIS": "Individual",
           "CHATS_STATUS": "Status (publicacoes)"}.get(tipo, "")
    partes = [f"CONVERSA: {nome}", f"Tipo: {rot}", f"Aplicativo: {app}"]
    if n_part:
        partes.append(f"Participantes: {n_part}")
    return " | ".join(partes)


# ============================================================================
# Skype: leitura direta dos bancos quando o parser do IPED falhou
# ============================================================================
# Esquema classico (main.db: Conversations/Messages/Participants) e Skype 8+ (s4l-*.db:
# tabelas conversations*/messages* com o registro em JSON na coluna nsp_data).

def _skype_texto(corpo):
    corpo = re.sub(r"(?is)<URIObject[^>]*>.*?</URIObject>", " [arquivo/midia] ", corpo or "")
    corpo = re.sub(r"(?is)<(partlist|topicupdate|addmember|deletemember)[^>]*>.*?</\1>", "", corpo)
    corpo = re.sub(r"(?is)<ss type=\"[^\"]*\">(.*?)</ss>", r"\1", corpo)
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", corpo))).strip()


def _skype_hora(valor):
    try:
        v = float(valor)
    except (TypeError, ValueError):
        try:
            return datetime.datetime.fromisoformat(str(valor).replace("Z", "+00:00")).astimezone(
                datetime.timezone.utc)
        except ValueError:
            return None
    if v > 1e11:      # milissegundos
        v /= 1000.0
    try:
        return datetime.datetime.fromtimestamp(v, datetime.timezone.utc) if v > 0 else None
    except (OverflowError, OSError, ValueError):
        return None


_SKYPE_SISTEMA = {10: "adicionou participante(s)", 12: "removeu participante(s)", 13: "saiu da conversa",
                  2: "alterou o assunto", 30: "chamada iniciada", 39: "chamada encerrada",
                  50: "pedido de contato", 51: "contato aceito", 53: "contato bloqueado",
                  68: "transferencia de arquivo", 201: "enviou imagem", 253: "enviou video"}


def _skype_montar(msgs):
    """msgs: [(datetime|None, autor, texto, sistema)] -> (linhas, n_msg)."""
    msgs.sort(key=lambda x: (x[0] is None, x[0] or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)))
    linhas, dia_atual, n = [], None, 0
    for dt, autor, texto, sistema in msgs:
        if not texto:
            continue
        dia = dt.strftime("%d/%m/%Y") if dt else "sem data"
        if dia != dia_atual:
            linhas.append(f"\n=== {dia} ===")
            dia_atual = dia
        hora = dt.strftime("%H:%M:%S") if dt else "--:--:--"
        linhas.append(f"[{hora}] [SISTEMA] {autor + ' ' if autor else ''}{texto}" if sistema
                      else f"[{hora}] {autor or '?'}: {texto}")
        n += 1
    return "\n".join(linhas).strip(), n


def _skype_classico(con):
    tabs = {t.lower() for (t,) in con.execute("select name from sqlite_master where type='table'")}
    if not {"conversations", "messages"} <= tabs:
        return None
    col = lambda t: {r[1].lower() for r in con.execute(f'pragma table_info("{t}")')}
    cc, cm = col("Conversations"), col("Messages")
    sel = lambda cols, nomes: ", ".join(n if n in cols else "NULL" for n in nomes)
    convs = {}
    for cid, ident, tipo, disp, topic in con.execute(
            f"select {sel(cc, ['id', 'identity', 'type', 'displayname', 'meta_topic'])} from Conversations"):
        convs[cid] = {"id": ident or str(cid), "nome": disp or topic or ident or f"conversa {cid}",
                      "grupo": tipo == 2 or str(ident or "").startswith("#") or str(ident or "").startswith("19:"),
                      "participantes": set(), "msgs": []}
    if "participants" in tabs:
        for cid, ident in con.execute("select convo_id, identity from Participants"):
            if cid in convs and ident:
                convs[cid]["participantes"].add(ident)
    for cid, autor, disp, ts, tipo, corpo in con.execute(
            f"select {sel(cm, ['convo_id', 'author', 'from_dispname', 'timestamp', 'type', 'body_xml'])} from Messages"):
        c = convs.setdefault(cid, {"id": str(cid), "nome": f"conversa {cid}", "grupo": False,
                                   "participantes": set(), "msgs": []})
        quem = f"{disp} ({autor})" if disp and autor and disp != autor else (disp or autor or "")
        texto = _skype_texto(corpo)
        sistema = tipo in _SKYPE_SISTEMA and tipo not in (61, 60)
        if sistema:
            texto = _SKYPE_SISTEMA[tipo] + (f": {texto}" if texto else "")
        if autor:
            c["participantes"].add(autor)
        c["msgs"].append((_skype_hora(ts), quem, texto, sistema))
    return list(convs.values())


def _skype_s4l(con):
    tabs = [t for (t,) in con.execute("select name from sqlite_master where type='table'")]
    t_msg = [t for t in tabs if t.lower().startswith("messages")]
    t_conv = [t for t in tabs if t.lower().startswith("conversations")]
    if not t_msg or "nsp_data" not in {r[1].lower() for r in con.execute(f'pragma table_info("{t_msg[0]}")')}:
        return None
    convs = {}

    def conv(cid):
        return convs.setdefault(cid, {"id": cid, "nome": cid, "participantes": set(), "msgs": [],
                                      "grupo": cid.startswith("19:")})
    for t in t_conv:
        for (dado,) in con.execute(f'select nsp_data from "{t}"'):
            try:
                j = json.loads(dado)
            except (TypeError, ValueError):
                continue
            cid = j.get("id") or j.get("conversationId")
            if not cid:
                continue
            c = conv(cid)
            tp = j.get("threadProperties") or j.get("_threadProps") or {}
            c["nome"] = tp.get("topic") or j.get("displayName") or j.get("topic") or c["nome"]
            for mbr in (j.get("members") or tp.get("members") or []):
                if isinstance(mbr, dict) and mbr.get("id"):
                    c["participantes"].add(mbr["id"])
    for t in t_msg:
        for (dado,) in con.execute(f'select nsp_data from "{t}"'):
            try:
                j = json.loads(dado)
            except (TypeError, ValueError):
                continue
            cid = j.get("conversationId") or j.get("conversationid")
            if not cid:
                continue
            c = conv(cid)
            autor = j.get("creator") or j.get("from") or ""
            autor = autor.rsplit("/", 1)[-1] if isinstance(autor, str) else ""
            quem = j.get("imdisplayname") or j.get("creatorDisplayName") or autor
            tipo = str(j.get("messagetype") or j.get("messageType") or "")
            texto = _skype_texto(j.get("content") or "")
            sistema = tipo.startswith(("ThreadActivity", "Event/", "Control/"))
            if tipo.startswith(("RichText/Media", "RichText/UriObject")):
                texto = "[arquivo/midia] " + texto
            if autor:
                c["participantes"].add(autor)
            c["msgs"].append((_skype_hora(j.get("createdTime") or j.get("originalarrivaltime")
                                          or j.get("composetime")), quem, texto, sistema))
    return list(convs.values())


def skype_conversas(dados):
    """Bytes de um banco do Skype -> ([conversas], motivo). Cada conversa: nome, grupo,
    participantes, texto, n_msg. Lista vazia + motivo quando o banco nao e do Skype."""
    fd, tmp = tempfile.mkstemp(suffix=".db", prefix="extrator4iped_skype_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(dados)
        con = sqlite3.connect(f"file:{urllib.request.pathname2url(tmp)}?mode=ro", uri=True)
        try:
            convs = _skype_classico(con)
            if convs is None:
                convs = _skype_s4l(con)
        finally:
            con.close()
    except sqlite3.DatabaseError as e:
        return [], f"banco Skype ilegivel: {e}"
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if convs is None:
        return [], "marcado como Skype pelo IPED, mas sem tabelas de conversas do Skype"
    saida = []
    for c in convs:
        texto, n = _skype_montar(c["msgs"])
        if n:
            saida.append({"nome": str(c["nome"]), "id": str(c["id"]), "grupo": bool(c["grupo"]) or
                          len(c["participantes"]) > 2, "participantes": sorted(c["participantes"]),
                          "texto": texto, "n_msg": n})
    return saida, ("" if saida else "banco do Skype sem mensagens")


# ============================================================================
# Relatorio de extracao em PDF (laudo/anexo com sumario): conversas da secao "Redes Sociais"
# ============================================================================
# Anexos de laudo gerados a partir do UFED (ex.: Policia Cientifica do Parana, lidos no FERA) trazem,
# em "N.M Redes Sociais", uma subsecao por aplicativo e conta ("1.9.4 Threema (ABCD1234)") com as
# conversas em tabela: "1." Identificador, Primeiro/Ultimo registro, Participantes ("id = nome
# (este aparelho)") e Mensagens ("[dd/mm/aaaa hh:mm:ss] <Nome>: texto", "Anexo: arquivo"). Quando o
# IPED processa a pasta do anexo, ele so decodifica os bancos que conhece (WhatsApp...); conversas de
# Snapchat, Threema, TikTok etc. existem apenas no PDF - e o PDF inteiro e grande demais para o texto
# do IPED. Aqui as subsecoes sao localizadas pelo sumario (marcadores) e cada conversa vira um item.

_RE_SECAO_REDES = re.compile(r"(?i)^(\d+(?:\.\d+)*)\s+redes\s+sociais\s*$")
_RE_NUM_TITULO = re.compile(r"^(\d+(?:\.\d+)*)\s+(.+?)\s*$")
_RE_ITEM_PDF = re.compile(r"^(\d+)\.$")
_RE_MSG_PDF = re.compile(r"^\[([^\]]*)\]\s*<([^>]*)>:?\s?(.*)$")
_RE_DATA_HORA = re.compile(r"^(\d{2}/\d{2}/\d{4})\s+(\d{2}:\d{2}(?::\d{2})?)")
_RE_CAMPO_PDF = re.compile(r"^([A-Za-zÀ-ÿ][\wÀ-ÿ ]{1,40}):\s*(.*)$")
_RE_TABELA_PDF = re.compile(r"^Tabela \d+: ")
_RE_LEGENDA_PDF = re.compile(r"(?i)^\(#[^)]*\)\s+indica\b")
_CAB_TABELA_PDF = ("Item", "Detalhes da Conversação", "Detalhes da Conversacao")
_RE_APP_CONTA = re.compile(r"^(.*?)\s*(?:\(([^()]*)\))?\s*$")


def _paginas_sumario(doc, arquivo):
    """[(nivel, titulo, pagina 0-based ou None)]; None = a entrada aponta para outro volume."""
    proprio = os.path.basename(arquivo).casefold()
    out = []
    for nivel, titulo, pg, dest in doc.get_toc(simple=False):
        p = pg - 1 if isinstance(pg, int) and pg > 0 else None
        if p is None and isinstance(dest, dict):
            alvo = dest.get("file") or ""
            arq, _, frag = alvo.partition("#")
            nome = frag.split("nameddest=", 1)[1] if "nameddest=" in frag else dest.get("nameddest")
            if nome and (not arq or os.path.basename(arq).casefold() == proprio):
                try:
                    r = doc.resolve_link("#nameddest=" + nome)
                    if r and r[0] is not None:
                        p = r[0] if isinstance(r[0], int) else r[0][1]
                except Exception:
                    p = None
        out.append((nivel, (titulo or "").strip(), p if isinstance(p, int) and p >= 0 else None))
    return out


def _repetidas_pdf(doc, amostra=40):
    """Cabecalho e rodape do laudo: linhas (numeros normalizados) do topo/base de muitas paginas."""
    n = doc.page_count
    if n < 3:
        return set()
    idx = sorted({int(i * (n - 1) / (amostra - 1)) for i in range(amostra)}) if n > amostra else range(n)
    cont = {}
    for i in idx:
        ls = [l.strip() for l in doc[i].get_text().splitlines() if l.strip()]
        for l in set(ls[:6] + ls[-3:]):
            k = re.sub(r"\d+", "9", l)
            cont[k] = cont.get(k, 0) + 1
    return {k for k, v in cont.items() if v >= max(2, len(idx) * 0.5)}


def _linhas_secao(doc, ini, fim, repetidas):
    """[(linha, pagina 1-based)] sem cabecalho/rodape do laudo e sem o cabecalho repetido da tabela."""
    linhas = []
    for i in range(ini, min(fim, doc.page_count - 1) + 1):
        ls = [_RE_ESPACOS_ESPECIAIS.sub(" ", _RE_INVISIVEIS.sub("", l.replace("\x00", ""))).rstrip()
              for l in doc[i].get_text().splitlines()]
        j = 0
        while j < len(ls):
            l = ls[j].strip()
            if not l or re.sub(r"\d+", "9", l) in repetidas or _RE_LEGENDA_PDF.match(l):
                j += 1
                continue
            if _RE_TABELA_PDF.match(l):    # cabecalho da tabela, repetido em cada pagina
                j += 1
                while j < len(ls) and ls[j].strip() in _CAB_TABELA_PDF:
                    j += 1
                continue
            linhas.append((l, i + 1))
            j += 1
    return linhas


def _recortar(linhas, numero, titulo, prox):
    """Do titulo da subsecao ("1.9.4" + "Threema (...):") ate o titulo da proxima."""
    def eh_titulo(i, num, tit):
        if linhas[i][0] != num:
            return False
        seg = linhas[i + 1][0] if i + 1 < len(linhas) else ""
        return seg.split(" ", 1)[0].rstrip(":").casefold() == tit.split(" ", 1)[0].rstrip(":").casefold()
    a = next((i for i in range(len(linhas)) if eh_titulo(i, numero, titulo)), 0)
    b = len(linhas)
    if prox:
        b = next((i for i in range(a + 1, len(linhas)) if eh_titulo(i, *prox)), len(linhas))
    return linhas[a:b]


def _conversas_secao(linhas):
    """Conversas ("1." ... "Mensagens:") de uma subsecao."""
    convs, atual, modo = [], None, None
    for i, (l, pag) in enumerate(linhas):
        if _RE_ITEM_PDF.match(l) and i + 1 < len(linhas) and _RE_CAMPO_PDF.match(linhas[i + 1][0]):
            atual = {"item": int(l[:-1]), "campos": {}, "participantes": [], "msgs": [], "pag_ini": pag, "pag_fim": pag}
            convs.append(atual)
            modo = "campos"
            continue
        if atual is None:
            continue
        atual["pag_fim"] = pag
        if modo in ("campos", "part") and l == "Participantes:":
            modo = "part"
            continue
        if modo in ("campos", "part") and (l == "Mensagens:" or l.startswith("Mensagens: ")):
            if l[10:].strip():                 # "Mensagens: (#N/D)": conversa sem mensagens
                atual["campos"]["Mensagens"] = l[10:].strip()
            modo = "msgs"
            continue
        if modo == "campos":
            m = _RE_CAMPO_PDF.match(l)
            if m and m.group(1).strip() == "Participantes":     # "Participantes: id = nome" na mesma linha
                atual["participantes"].append(m.group(2).strip())
                modo = "part"
            elif m:
                atual["campos"][m.group(1).strip()] = m.group(2).strip()
            continue
        if modo == "part":
            if " = " in l or not atual["participantes"]:
                atual["participantes"].append(l)
            else:                              # nome quebrado em duas linhas
                atual["participantes"][-1] += " " + l
            continue
        m = _RE_MSG_PDF.match(l)
        if m:
            atual["msgs"].append([m.group(1).strip(), m.group(2).strip(), m.group(3).strip(), []])
        elif atual["msgs"]:
            if l.startswith("Anexo:"):
                atual["msgs"][-1][3].append(l[6:].strip())
            else:
                atual["msgs"][-1][2] = (atual["msgs"][-1][2] + " " + l).strip()
    return convs


def _participante(p):
    """'id = nome (este aparelho)' -> (rotulo, eh_este_aparelho)."""
    ident, sep, nome = p.partition(" = ")
    if not sep:
        ident, nome = "", p
    este = "(este aparelho)" in nome
    nome = nome.replace("(este aparelho)", "").strip()
    ident = ident.strip()
    rot = f"{nome} ({ident})" if nome and ident and nome != ident else (nome or ident)
    return rot + (" [este aparelho]" if este else ""), este


def texto_conversa_pdf(cv):
    """(tipo, nome da conversa, participantes, texto) no mesmo formato dos chats do IPED."""
    part = [_participante(p) for p in cv["participantes"]]
    outros = [r for r, este in part if not este]
    tipo = "CHATS_GRUPOS" if len(part) > 2 else "CHATS_INDIVIDUAIS"
    nome = (outros[0] if len(outros) == 1 else
            ", ".join(outros[:4]) + (f" e mais {len(outros) - 4}" if len(outros) > 4 else "")) or \
        cv["campos"].get("Identificador", "") or f"conversa {cv['item']}"
    linhas, dia = [], None
    for dh, quem, txt, anexos in cv["msgs"]:
        m = _RE_DATA_HORA.match(dh)
        data, hora = (m.group(1), m.group(2)) if m else ("", dh)
        if data != dia:
            linhas.append(f"\n=== {data or 'sem data'} ===")
            dia = data
        linhas.append(f"[{hora}] {quem or '?'}: {txt}".rstrip())
        linhas.extend(f"    <ANEXO: {a}>" for a in anexos)
    return tipo, nome, [r for r, _ in part], "\n".join(linhas).strip()


def conversas_relatorio_pdf(arquivo, ignorar=lambda app: False):
    """Le as subsecoes de "Redes Sociais" de um relatorio PDF. ignorar(app) -> True pula a subsecao
    (aplicativo cujas conversas o IPED ja decodificou). Retorna [(app, conta, titulo, conversa)];
    a conversa traz "pag_ini"/"pag_fim" (1-based) para localizar no PDF."""
    import pymupdf
    doc = pymupdf.open(arquivo)
    try:
        toc = _paginas_sumario(doc, arquivo)
        alvos = []
        for i, (nivel, tit, pg) in enumerate(toc):
            if not _RE_SECAO_REDES.match(tit):
                continue
            for j in range(i + 1, len(toc)):
                n2, t2, p2 = toc[j]
                if n2 <= nivel:
                    break
                if n2 != nivel + 1 or p2 is None:
                    continue
                prox = next((toc[k] for k in range(j + 1, len(toc)) if toc[k][0] <= n2), None)
                alvos.append((t2, p2, prox))
        if not alvos:
            return []
        repetidas = _repetidas_pdf(doc)
        out = []
        for tit, ini, prox in alvos:
            m = _RE_NUM_TITULO.match(tit)
            numero, resto = (m.group(1), m.group(2)) if m else ("", tit)
            ma = _RE_APP_CONTA.match(resto)
            app = re.sub(r"\s+\d+$", "", ma.group(1)).strip() or resto
            conta = (ma.group(2) or "").strip()
            if ignorar(app):
                continue
            fim = prox[2] if prox and prox[2] is not None else doc.page_count - 1
            mp = _RE_NUM_TITULO.match(prox[1]) if prox else None
            linhas = _recortar(_linhas_secao(doc, ini, fim, repetidas), numero, resto,
                               (mp.group(1), mp.group(2)) if mp else None)
            for cv in _conversas_secao(linhas):
                out.append((app, conta, tit, cv))
        return out
    finally:
        doc.close()


# ============================================================================
# Montagem do texto de um item
# ============================================================================

PROPS_OCULTAS = {
    "id", "parentId", "parentIds", "evidenceUUID", "luceneId", "thumbnail", "treeNode",
    "subitemId", "offset", "trackId", "parentTrackId", "containerTrackId", "isDir", "isRoot",
    "hasChildren", "ext", "timeout", "metaAddress", "MFTSequence", "fileSystemId", "content",
    "name", "path", "hash", "category", "created", "modified", "accessed", "changed", "size",
    "type", "contentType", "subitem", "carved", "deleted", "timeStamp", "timeEvent", "globalId",
    "md5", "sha-1", "sha-256", "sha-512", "edonkey", "textSize", "hasPreview", "hasSubitem",
    "numSubItems", "numCarved", "dataSourcePath", "dataSourceDecoder", "idInDataSource",
    "compressRatioLZ4", "extMismatch", "isDecodedData", "subitemDepth", "linkedItems",
    "hasThumb", "isSubitem", "ocrCharCount", "parsed", "previewExt", "carvedId",
    "numCarvedAndFrags", "parserException", "embeddedRelationshipId", "resourceName",
}
# metadados tecnicos (parsers, carving, regex automaticos do IPED, cabecalhos HTML/PDF/imagem)
PREFIXOS_OCULTOS = ("X-TIKA", "X-Parsed", "similarity", "face", "phash", "photoDNA", "hashDb",
                    "audio:transcri", "language:", "_", "nudity", "led", "kff", "ahocorasick",
                    "imageSimilarity", "common:dc:title", "Regex:", "html:", "Carved", "Indexer-",
                    "Content-", "dc:", "dcterms:", "meta:", "pdf:", "pdfa:", "xmp", "access_permission",
                    "database:", "canonical", "tiff:", "exif:", "Exif", "Image ", "Compression ",
                    "Chroma ", "Data ", "Dimension ", "Transparency ", "File ", "Number of ",
                    "Component ", "Huffman ", "Thumbnail ", "Unknown tag", "icc:", "IHDR", "sBIT",
                    "pHYs", "tEXt", "zTXt", "Text TextEntry", "height", "width", "tika")

# Arquivos que nunca trazem texto util ao Gemini: bancos de dados e binarios (os registros
# uteis viram itens proprios no IPED), e codigo-fonte/recursos de aplicativos e paginas.
_EXT_BANCO_BINARIO = {"db", "sqlite", "sqlite3", "sqlitedb", "db-wal", "db-journal", "db-shm",
                      "wal", "key", "pb", "data", "dat", "bin", "ldb", "realm", "plist"}
_RE_NOME_CODIGO = re.compile(
    r"\.(js|mjs|cjs|ts|jsx|tsx|py|pyc|css|scss|less|cmake|json|java|kt|c|cc|cpp|h|hpp|cs|php|rb|go|"
    r"rs|swift|sh|bat|ps1|lua|pl|xml|xsd|xsl|yaml|yml|toml|ini|cfg|conf|config|properties|map|"
    r"pb|proto|data|gradle|smali|svg|wasm)(\[\d+\])?(\.html?)?$", re.I)
_RE_CAMINHO_RECURSO = re.compile(
    r"(web-res\.zip|[-/_]static/|/assets?/|node_modules|site-packages|/_vendor/|dist-info|"
    r"egg-info|/app_webview|/code cache/|/js/|/css/|/fonts?/)", re.I)


def eh_banco_ou_binario(props):
    ct = prop(props, "contentType").lower()
    # conversas montadas pelo IPED (x-whatsapp-chat, x-telegram-chat...) nao sao bancos; ja o banco
    # que as originou (ChatStorage.sqlite = x-whatsapp-chatstorage, msgstore.db) e so a fonte delas
    if re.search(r"chat$", ct):
        return False
    if re.search(r"(-db\b|-db-|sqlite|database|octet-stream|x-protobuf|x-plist)", ct):
        return True
    return prop(props, "ext").lower() in _EXT_BANCO_BINARIO


def eh_codigo_ou_recurso(props):
    nome, caminho = prop(props, "name"), prop(props, "path").replace("\\", "/")
    return bool(_RE_NOME_CODIGO.search(nome) or _RE_CAMINHO_RECURSO.search(caminho))


_RE_SIMBOLOS_CODIGO = re.compile(r"[{};=<>()\[\]$\\`]")  # "|" fica de fora: separa colunas de tabelas
_RE_CTRL = re.compile("[\x80-\x9f�§¤¶þÞðÐ]")


_RE_MARCAS_CODIGO = re.compile(r"(\bfunction\b|\bvar\b|\breturn\b|=>|\bimport\b|\bdef\b|#include|<script|"
                               r"\bconst\b|\bclass\b|\{\s*\}|;\s*\}|\bif\s*\(|\bfor\s*\(|!important|@media)")


def texto_e_lixo(texto, pode_ser_codigo=True):
    """Motivo se o texto for codigo/CSS/JavaScript ou binario ilegivel; '' se for texto util.
    Calibrado em caso real: PDFs com tabelas tem muitos simbolos mas nenhuma marca de codigo;
    paginas HTML tem caracteres invisiveis de formatacao (ja removidos em limpar_texto)."""
    # URLs longas (historico, pesquisas) nao indicam codigo: sao medidas sem elas
    amostra = _RE_URL.sub(" URL ", texto[:20000])
    n = len(amostra)
    if n < 40:
        return ""
    ilegiveis = sum(1 for ch in amostra if not (ch.isprintable() or ch in "\n\t")) + len(_RE_CTRL.findall(amostra))
    ilegiveis += sum(1 for ch in amostra if 0xE000 <= ord(ch) <= 0xF8FF)  # area de uso privado
    letras = sum(1 for ch in amostra if ch.isalpha()) / n
    # documentos reais em portugues podem ter 3-6% de simbolos perdidos (ex.: emojis) e seguem
    # legiveis; binarios/PDFs sem texto passam de 10% ou quase nao tem letras
    if ilegiveis / n > 0.10 or (ilegiveis / n > 0.03 and letras < 0.40):
        return "texto ilegivel (binario ou codificacao desconhecida)"
    if pode_ser_codigo:
        simbolos = len(_RE_SIMBOLOS_CODIGO.findall(amostra)) / n
        marcas = len(_RE_MARCAS_CODIGO.findall(amostra))
        if simbolos > 0.05 and marcas >= 5:
            return "codigo-fonte (JavaScript, CSS, scripts)"
        # separa tambem por virgula/ponto e virgula: em CSV os campos vem colados ("Ana,+55...,a@b.com")
        palavras = [w for w in re.split(r"[\s,;|\t]+", amostra) if w]
        if sum(len(w) for w in palavras) / max(1, len(palavras)) > 22 and marcas >= 2:
            return "codigo compactado (minificado)"
    return ""


_RE_NOME_SOFTWARE = re.compile(r"^(METADATA|PKG-INFO|LICEN[CS]E|COPYING|NOTICE|README|CHANGELOG|"
                               r"CHANGES|AUTHORS|CONTRIBUTING|RECORD|WHEEL)([._\[].*)?$"
                               # entradas do cache do Chrome/Chromium ("Simple Cache": 16 hex + _0/_1/_s)
                               r"|^[0-9a-f]{16}_[01s](\[\d+\])?(\.html?)?$", re.I)
_PARAMS_PESQUISA = ("q", "query", "search_query", "search", "text", "keyword", "k", "p", "oq")
_RE_URL = re.compile(r"https?://[^\s|<>\"']+")


def simplificar_url(url):
    """Remove parametros de rastreamento e destaca o termo pesquisado (Google, YouTube etc.)."""
    try:
        p = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(p.query)
    except ValueError:
        return url
    termo = next((q[k][0].strip() for k in _PARAMS_PESQUISA if q.get(k) and q[k][0].strip()), "")
    base = f"{p.scheme}://{p.netloc}{p.path}"
    if termo:
        return f'{base} (pesquisa: "{termo}")'
    return base if len(url) > 120 else url


# Conteudo sem interesse para a investigacao (validado em caso real: manual do Python IDLE
# = 53 termos tecnicos/1000 palavras; documentos legitimos <= 9)
_RE_TERMOS_SOFTWARE = re.compile(
    r"\b(python|javascript|java|function|functions|module|modules|class|classes|method|methods|"
    r"api|sdk|install|installation|pip|npm|library|libraries|parameter|parameters|argument|"
    r"arguments|syntax|compiler|interpreter|debugger|source code|repository|github|license|"
    r"licensed|version|versions|import|configuration|config|plugin|plugins|editor|shell|"
    r"command|commands|default|deprecated|documentation|tutorial|keyword|variable|variables|"
    r"string|integer|boolean|exception|runtime|thread|callback|framework|package|packages)\b", re.I)
_RE_TERMOS_TELEMETRIA = re.compile(
    r"\b(battery|voltage|voltage_now|current_now|capacity|temp|temperature|thermal|thermal_level|"
    r"cpu|charge|charging|discharging|bms\w*|soh|battery_soh|screen_state|usb\w*|typec\w*|rssi|"
    r"brightness|uptime|pd_verified|cycle_count)\b", re.I)
_RE_IDENTIFICADOR = re.compile(r"\b[a-z]+[A-Z][A-Za-z0-9]*\b|\b[a-z0-9]+_[a-z0-9_]+\b")
_RE_METADADOS_EMBUTIDOS = re.compile(r"(?ms)^METADADOS:\n.*?^-{10,}[ \t]*$\n?")


_ASSINATURAS_FERRAMENTA = ("Analisador de Histórico de Localizações", "Gerência de Marcadores",
                           "MobileMerger", "IPED Forensic Report", "Relatório do IPED")


def motivo_irrelevante(texto):
    """Motivo para descartar documentos/planilhas sem interesse investigativo, ou ''."""
    if sum(1 for a in _ASSINATURAS_FERRAMENTA if a in texto) >= 1 and len(texto.split()) < 3000:
        return "tela/ajuda de ferramenta forense (os dados ficam em arquivo proprio)"
    palavras = texto.split()
    n = len(palavras)
    if n >= 200 and len(_RE_TERMOS_SOFTWARE.findall(texto)) / n * 1000 > 25:
        return "documentacao de software"
    cabecalho = " ".join(texto.splitlines()[:3])
    if len({t.lower() for t in _RE_TERMOS_TELEMETRIA.findall(cabecalho)}) >= 3:
        return "registro tecnico do aparelho (telemetria)"
    linhas = [l for l in texto.splitlines() if l.strip()]
    if len(linhas) >= 3 and sum(1 for l in linhas if _RE_IDENTIFICADOR.search(l)) / len(linhas) >= 0.6:
        return "dados de configuracao de aplicativo"
    return ""


_RE_CAMPO_VAZIO = re.compile(r"(?m)^[^\n:]{1,60}:[ \t]*(-|null|none|n/a|undefined)?[ \t]*$\n?", re.I)


def bloco_propriedades(props, texto=""):
    """Propriedades uteis do item, sem metadados tecnicos e sem repetir o que ja esta no texto."""
    linhas = []
    for k in sorted(props):
        if k in PROPS_OCULTAS or k.startswith(PREFIXOS_OCULTOS):
            continue
        vals = props[k] if isinstance(props[k], list) else [props[k]]
        vals = [str(v).strip() for v in vals if str(v).strip() not in ("", "-", "null")]
        vals = [_RE_URL.sub(lambda m: simplificar_url(m.group(0)), v) for v in vals]
        vals = [v for v in dict.fromkeys(vals) if v not in texto]
        if vals:
            linhas.append(f"{k}: {' | '.join(vals)[:2000]}")
    return "\n".join(linhas)


_TIPOS_LOCAL = ((0x02, "GPS"), (0x04, "WiFi"), (0x08, "ERB"), (0x10, "Arquivo"), (0x20, "Aplicativo"),
                (0x40, "Busca"), (0x01, "Desconhecido"))


def _js_para_json(trecho):
    trecho = re.sub(r"(?m)^\s*//.*$", "", trecho)
    # separa os textos entre aspas: os ajustes abaixo valem so fora deles
    partes = re.split(r"('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")", trecho)
    for i in range(0, len(partes), 2):
        # numeros hexadecimais (os "deviceTag" entre aspas ficam como texto)
        fora = re.sub(r"(?<![\w.])0x([0-9a-fA-F]+)\b", lambda m: str(int(m.group(1), 16)), partes[i])
        # sinal "+" explicito (ex.: +12.34567, em algumas versoes do MobileMerger): o JSON nao aceita
        partes[i] = re.sub(r"(?<![\w.])\+(?=\.?\d)", "", fora)
    for i in range(1, len(partes), 2):
        if partes[i].startswith("'"):
            partes[i] = json.dumps(partes[i][1:-1].replace("\\'", "'"))
    return json.loads(re.sub(r",\s*([\]}])", r"\1", "".join(partes)))


def _js_const(texto, nome):
    m = re.search(r"(?:const|var|let)\s+" + nome + r"\s*=\s*(\[.*?\]);", texto, re.S)
    return _js_para_json(m.group(1)) if m else None


def localizacoes_mobilemerger(texto):
    """Converte o location_data.js do MobileMerger em registros legiveis (data, hora,
    coordenadas, tipo, descricao e link do mapa). Retorna '' se o formato nao for reconhecido."""
    try:
        marcadores = _js_const(texto, "historyData") or []
        datas = _js_const(texto, "dateIndices") or []
        dispositivos = _js_const(texto, "deviceData") or []
    except (ValueError, TypeError):
        return ""
    if not marcadores:
        return ""

    def tipos(mask):
        return "/".join(n for bit, n in _TIPOS_LOCAL if mask & bit) or "?"

    def linha(loc, data, recuo=""):
        lat, lon, mask, ini, fim = loc[0], loc[1], loc[2], loc[3], loc[4]
        vel, n, desc = (loc[5] if len(loc) > 5 else ""), (loc[6] if len(loc) > 6 else 1), \
            (loc[8] if len(loc) > 8 else "")
        hora = ini if ini == fim else f"{ini} a {fim}"
        extra = f" | {n} registros" if isinstance(n, int) and n > 1 else ""
        rotulo = desc if desc.startswith(tipos(mask)) else f"{tipos(mask)} | {desc}"
        return (f"{recuo}[{data} {hora}] {lat}, {lon} | {rotulo}{extra}"
                f" | vel. max {vel} km/h | https://www.google.com/maps?q={lat},{lon}")

    saida = ["Localizacoes consolidadas pela ferramenta MobileMerger (anexo do laudo)."]
    for d in dispositivos:
        if len(d) >= 3:
            saida.append(f"Dispositivo {d[3] if len(d) > 3 else ''}: registros de {d[0]} a {d[1]}"
                         f" (total {d[2][0] if d[2] else '?'})")
    saida.append("")
    for i, mk in enumerate(marcadores, 1):
        idx = mk[0] if mk and isinstance(mk[0], int) else 0
        data = datas[idx][0] if idx < len(datas) else "?"
        locs = [x for x in mk[2:] if isinstance(x, list) and len(x) >= 5]
        if not locs:
            continue
        saida.append(f"MARCADOR {i}: " + linha(locs[0], data))
        for sub in locs[1:]:
            saida.append(linha(sub, data, "    sub-registro: "))
    return "\n".join(saida)


_CAMPOS_EMAIL = (
    ("De", ("Message-From", "Message:From", "Communication:From", "common:dc:creator", "Author")),
    ("Para", ("Message-To", "Message:To", "Communication:To")),
    ("Cc", ("Message-Cc", "Message:Cc")),
    ("Cco", ("Message-Bcc", "Message:Bcc")),
    ("Data", ("Communication:Date", "Message:Raw-Header:Date", "dcterms:created",
              "%ms:Message:Raw-Header:X-Initial-Insertion-Local-Timestamp-Ms", "@created")),
    ("Assunto", ("subject", "dc:title", "common:dc:title", "Message:Raw-Header:Subject")),
    ("Conversa", ("Message:Raw-Header:Thread-ID", "Message:Raw-Header:X-Thread-ID")),
    ("Tipo", ("Message:Raw-Header:X-Message-Content-Type", "Message:Raw-Header:X-Message-Placeholder-Type")),
    ("Anexos", ("Message:AttachmentCount",)),
    # identificador unico: mensagens distintas sem corpo nunca sao tratadas como duplicadas
    ("ID da mensagem", ("Message:Raw-Header:Message-ID", "Message-ID")),
)


def _ms_para_data(valor):
    """Epoch em milissegundos -> 'AAAA-MM-DD HH:MM:SS UTC' ('' se invalido)."""
    try:
        ms = int(float(str(valor).strip()))
        if not 10**11 < ms < 10**14:
            return ""
        return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (ValueError, OverflowError, OSError):
        return ""


def bloco_email(props, texto=""):
    """Cabecalho legivel do e-mail/mensagem (De, Para, Data, Assunto...), sem repetir o corpo."""
    linhas = []
    for rotulo, chaves in _CAMPOS_EMAIL:
        vals = []
        for k in chaves:
            if k.startswith("@"):   # data do item: so quando a mensagem nao traz data propria
                if vals:
                    continue
                k = k[1:]
            if k.startswith("%ms:"):  # data em milissegundos (mensagens de aplicativos)
                if vals:
                    continue
                d = _ms_para_data(prop(props, k[4:]))
                if d:
                    vals.append(d)
                continue
            v = props.get(k)
            for x in (v if isinstance(v, list) else [v]):
                x = str(x).strip() if x is not None else ""
                if (x and x not in ("-", "0") and re.search(r"\w", x) and not x.startswith("Saved by ")
                        and x not in vals and x not in texto):
                    vals.append(x)
        if vals:
            linhas.append(f"{rotulo}: {' | '.join(vals)[:1000]}")
    return "\n".join(linhas)


def compor_texto(chave, props, grupo, cli, cache, cfg):
    """Retorna (texto, origem_texto, observacao). Mesma rotina para todos os grupos."""
    hash_item = prop(props, "hash", "md5")
    min_ocr = int(cfg.get("min_ocr", 10))

    if grupo == "IMAGENS_OCR":
        ocr = limpar_texto(cache.texto_ocr(hash_item))
        if not ocr_relevante(ocr, min_ocr):
            return "", "", "sem OCR"
        return "[TEXTO OCR - IPED]\n" + ocr, "ocr", ""

    if grupo == "AUDIOS":
        tr = limpar_texto(cache.transcricao(hash_item) or prop(props, "audio:transcription"))
        if not tr:
            return "", "", "sem transcricao"
        return "[TRANSCRICAO DE AUDIO - IPED]\n" + tr, "transcricao", ""

    if prop(props, "name").lower() == NOME_MOBILEMERGER:
        try:
            locais = localizacoes_mobilemerger(cli.texto(chave))
        except Exception as e:
            return "", "", f"texto indisponivel: {e}"
        return (locais, "localizacoes MobileMerger", "") if locais else ("", "", "formato nao reconhecido")

    if eh_banco_ou_binario(props):
        return "", "", "banco de dados/arquivo binario (registros uteis sao itens proprios)"
    if grupo not in GRUPOS_CHAT + ("PDF", "EMAILS") and (
            eh_codigo_ou_recurso(props) or _RE_NOME_SOFTWARE.match(prop(props, "name"))):
        return "", "", "codigo-fonte ou recurso de aplicativo"

    obs = ""
    try:
        bruto = cli.texto(chave)
    except Exception as e:
        bruto, obs = "", f"texto indisponivel: {e}"

    origem = ""
    if grupo in GRUPOS_CHAT and parece_html(bruto):
        texto, part, n_msg, n_ocr, n_tr = chat_html_para_texto(bruto, cache, min_ocr)
        if texto and n_msg:
            cab = []
            if part:
                cab.append("Participantes: " + "; ".join(part))
            cab.append(f"Mensagens: {n_msg} | Imagens com OCR: {n_ocr} | Audios transcritos: {n_tr}")
            texto = "\n".join(cab) + "\n\n" + texto
            origem = "chat" + ("+ocr" if n_ocr else "") + ("+transcricao" if n_tr else "")
        elif texto and not n_msg and len(texto) > 300 and "===" not in texto:
            origem = "chat (formato nao reconhecido, texto simples)"   # HTML de chat desconhecido
        else:
            return "", "", "conversa sem mensagens legiveis"
    else:
        texto = html_para_texto(bruto) if parece_html(bruto) else limpar_texto(bruto)
        # blocos "METADADOS:" que o IPED anexa ao texto (imagens embutidas etc.)
        texto = limpar_texto(_RE_METADADOS_EMBUTIDOS.sub("", texto))
        lixo = texto_e_lixo(texto, pode_ser_codigo=grupo not in ("PDF", "EMAILS")) if texto else ""
        if lixo:
            return "", "", lixo
        # paginas HTML curtas sao telas de aplicativos ("Load failure", "Game Center"...)
        if grupo == "DOCUMENTOS" and "html" in prop(props, "contentType").lower() and contar_palavras(texto) < 40:
            return "", "", "fragmento de tela de aplicativo"
        if grupo in ("DOCUMENTOS", "PLANILHAS", "PDF"):
            motivo = motivo_irrelevante(texto)
            if motivo:
                return "", "", motivo
        if grupo in GRUPOS_ESTRUTURADOS:
            texto = limpar_texto(_RE_CAMPO_VAZIO.sub("", texto))
        if grupo == "NAVEGACAO":
            texto = _RE_URL.sub(lambda m: simplificar_url(m.group(0)), texto)
        origem = "texto" if texto else ""

    eh_pdf = grupo == "PDF" or "pdf" in prop(props, "contentType").lower()
    if eh_pdf or prop(props, "ocrCharCount") not in ("", "0"):
        ocr = limpar_texto(cache.texto_ocr(hash_item))
        if ocr_relevante(ocr, min_ocr) and ocr[:120] not in texto:
            texto = (texto + "\n\n" if texto else "") + "[TEXTO OCR - IPED (paginas digitalizadas)]\n" + ocr
            origem = (origem + "+ocr").lstrip("+")

    if grupo not in GRUPOS_CHAT:
        tr = cache.transcricao(hash_item) if hash_item else ""
        if tr and tr[:120] not in texto:
            texto += "\n\n[TRANSCRICAO DE AUDIO - IPED]\n" + limpar_texto(tr)
            origem = (origem + "+transcricao").lstrip("+")

    # e-mails/mensagens rfc822: remetente, destinatarios, assunto e tipo vem das propriedades
    # (em mensagens de aplicativos o corpo costuma vir vazio)
    if grupo == "EMAILS":
        cab = bloco_email(props, texto)
        if cab:
            texto = cab + ("\n\n" + texto if texto else "")
            origem = (origem + "+cabecalho").lstrip("+")

    # propriedades so nos grupos de registros (contatos, chamadas, localizacoes...)
    if cfg.get("incluir_props", True) and grupo in GRUPOS_ESTRUTURADOS:
        bp = bloco_propriedades(props, texto)
        if bp:
            texto = bp + ("\n" + texto if texto else "")
            origem = (origem + "+propriedades").lstrip("+")
    return texto, origem, obs


# ============================================================================
# Registros cronologicos (eventos do dispositivo, notificacoes, localizacoes)
# ============================================================================
# Cada item vira UMA linha "[data] conteudo (ID IPED n)", ordenadas por data e agrupadas por dia:
# bem mais legivel para o Gemini do que um bloco de propriedades por registro.

GRUPOS_CRONOLOGICOS = {"LOCALIZACOES", "NOTIFICACOES", "EVENTOS"}

_CHAVES_DATA = ("ufed:TimeStamp", "ufed:Timestamp", "ufed:StartTime", "ufed:DateTime", "ufed:Date",
                "Communication:Date", "exif:DateTimeOriginal", "image:Date/Time Original",
                "dcterms:created", "meta:creation-date", "modified", "created")
_UFED_IGNORAR = ("ufed:id", "ufed:source_index", "ufed:sourceindex", "ufed:extractionid",
                 "ufed:extractionname", "ufed:jumptargets", "ufed:deleted", "ufed:decoding")


def _props_min(props):
    """Copia das propriedades com chaves em minusculas (o IPED mistura 'ufed:' e 'UFED:')."""
    out = {}
    for k, v in props.items():
        vals = v if isinstance(v, list) else [v]
        vals = [str(x).strip() for x in vals if str(x).strip() not in ("", "-", "null")]
        if vals:
            out.setdefault(k.lower(), vals)
    return out


def _pm(pm, *chaves):
    for c in chaves:
        v = pm.get(c.lower())
        if v:
            return " | ".join(dict.fromkeys(v))
    return ""


def _data_legivel(valor):
    v = (valor or "").strip()
    if not v:
        return ""
    if re.fullmatch(r"\d{12,14}", v):
        return _ms_para_data(v)
    v = v.replace("T", " ")
    v = re.sub(r"\.\d+", "", v)
    return v.replace("Z", " UTC").strip()


def coordenadas(props):
    """Lista de (lat, lon) do item: common:geo:locations ou campos de latitude/longitude."""
    pm = _props_min(props)
    pares = []
    for v in pm.get("common:geo:locations", []):
        nums = re.findall(r"-?\d{1,3}\.\d+", v)
        for i in range(0, len(nums) - 1, 2):
            pares.append((nums[i], nums[i + 1]))
    if not pares:
        lat = _pm(pm, "ufed:Latitude", "geo:lat", "latitude", "html:homeaway:location:latitude")
        lon = _pm(pm, "ufed:Longitude", "geo:long", "longitude", "html:homeaway:location:longitude")
        if re.fullmatch(r"-?\d{1,3}(\.\d+)?", lat or "") and re.fullmatch(r"-?\d{1,3}(\.\d+)?", lon or ""):
            pares.append((lat, lon))
    return [(a, b) for a, b in dict.fromkeys(pares) if abs(float(a)) <= 90 and abs(float(b)) <= 180
            and (float(a), float(b)) != (0.0, 0.0)]


def _outros_ufed(pm, ja_usadas, limite=4):
    extras = []
    for k, v in pm.items():
        if k.startswith("ufed:") and k not in ja_usadas and not k.startswith(_UFED_IGNORAR) \
                and k not in (c.lower() for c in _CHAVES_DATA):
            extras.append(f"{k[5:]}: {' | '.join(v)[:200]}")
        if len(extras) >= limite:
            break
    return extras


def registro_cronologico(grupo, props):
    """(data, conteudo) de um registro, ou None se nao houver conteudo aproveitavel."""
    pm = _props_min(props)
    data = _data_legivel(_pm(pm, *_CHAVES_DATA))
    partes = []
    if grupo == "LOCALIZACOES":
        pares = coordenadas(props)
        if pares:
            lat, lon = pares[0]
            partes.append(f"{lat}, {lon}")
        fonte = _pm(pm, "ufed:Source", "ufed:Application", "ufed:Type")
        desc = _pm(pm, "ufed:Description", "ufed:Name", "ufed:Address", "ufed:Category")
        nome = prop(props, "name")
        if fonte:
            partes.append(f"origem: {fonte}")
        if desc:
            partes.append(desc[:400])
        elif nome and not nome.lower().startswith(("location", "localiza")):
            partes.append(f"arquivo: {nome}")
        if pares:
            partes.append(f"https://www.google.com/maps?q={pares[0][0]},{pares[0][1]}")
        if not pares and not desc:
            return None
    elif grupo == "NOTIFICACOES":
        app = _pm(pm, "ufed:ServiceIdentifier", "ufed:Source", "ufed:Application", "ufed:AppName")
        assunto = _pm(pm, "ufed:Subject", "ufed:Title", "ufed:From")
        corpo = _pm(pm, "ufed:Body", "ufed:Text", "Message-Body", "Communication:Body", "ufed:Message")
        status = _pm(pm, "ufed:Status")
        if not (assunto or corpo):
            return None
        partes.append(app or "app nao identificado")
        partes.append(f"{assunto}: {corpo}" if assunto and corpo else (assunto or corpo))
        if status:
            partes.append(f"status: {status}")
    else:  # EVENTOS
        usadas = {c.lower() for c in ("ufed:EventType", "ufed:Type", "ufed:Event", "ufed:Value", "ufed:Reason",
                                      "ufed:Description", "ufed:Source", "ufed:Element", "ufed:Status")}
        tipo = _pm(pm, "ufed:EventType", "ufed:Type", "ufed:Event", "ufed:Element") or prop(props, "category")
        for rotulo, chaves in (("valor", ("ufed:Value", "ufed:Status")), ("motivo", ("ufed:Reason",)),
                               ("", ("ufed:Description",)), ("origem", ("ufed:Source",))):
            v = _pm(pm, *chaves)
            if v:
                partes.append(f"{rotulo}: {v}" if rotulo else v)
        partes = [tipo] + partes + _outros_ufed(pm, usadas)
        if len(partes) <= 1 and not data:
            return None
    conteudo = " | ".join(p for p in partes if p)
    return (data, conteudo) if conteudo else None


# data de um item com GPS: a da foto (EXIF) ou a da mensagem antes da data do arquivo
_CHAVES_DATA_GPS = ("image:exif:DateTimeOriginal", "image:Exif SubIFD:Date/Time Original",
                    "Communication:Date", "common:dcterms:created") + _CHAVES_DATA


def registro_gps(props):
    """(data, conteudo) de uma foto, mensagem de chat, ponto de arquivo GPX/KML ou outro item com coordenadas, no mesmo
    formato dos demais registros de LOCALIZACOES; None se o item nao tiver coordenada valida."""
    pares = coordenadas(props)
    if not pares:
        return None
    pm = _props_min(props)
    lat, lon = pares[0]
    cat = prop(props, "category") or "?"
    de = _pm(pm, "Communication:From", "Message-From")
    caminho = prop(props, "path")
    if de or re.search(r"message|mensag", cat, re.I):
        partes = [f"localizacao enviada em chat (categoria IPED: {cat})"]
        if ">>" in caminho:
            partes.append(f"chat: {caminho.rsplit('>>', 1)[-1].strip()}")
        if de:
            partes.append(f"de: {de}")
        para = _pm(pm, "Communication:To", "Message-To")
        if para:
            partes.append(f"para: {para}")
    else:
        # ponto de um arquivo GPX/KML/KMZ do dispositivo (o IPED cria um subitem por ponto)
        conteiner = caminho.rsplit(">>", 1)[0].rsplit("/", 1)[-1] if ">>" in caminho else ""
        if re.search(r"\.(gpx|kml|kmz)\b", conteiner, re.I):
            partes = [f"ponto do arquivo {conteiner} (categoria IPED: {cat}): {prop(props, 'name')}"]
        else:
            g = grupo_de(cat)
            tipo = "foto" if g == "IMAGENS_OCR" else ("video" if re.search(r"video", cat, re.I) else "arquivo")
            partes = [f"{tipo} com GPS (categoria IPED: {cat}): {prop(props, 'name')}"]
    return (_data_legivel(_pm(pm, *_CHAVES_DATA_GPS)),
            " | ".join([f"{lat}, {lon}"] + partes + [f"https://www.google.com/maps?q={lat},{lon}"]))


def _xml(t):
    return htmllib.escape(str(t or ""), quote=True)


def gravar_kml(caminho, pontos, titulo):
    """pontos: [(lat, lon, nome, descricao, categoria IPED)] -> arquivo KML (Google Earth / Google My
    Maps). No balao de cada ponto, a categoria do IPED de onde veio a localizacao aparece em negrito."""
    with open(caminho, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.opengis.net/kml/2.2">\n'
                f"<Document><name>{_xml(titulo)}</name>\n")
        for lat, lon, nome, desc, cat in pontos:
            # HTML do balao; o escape impede que o texto feche o CDATA ("]]>" vira "]]&gt;")
            html = (f"<b>Categoria IPED: {_xml(cat)}</b><br/>" if cat else "") + _xml(desc)
            f.write(f"<Placemark><name>{_xml(nome)}</name><description><![CDATA[{html}]]></description>"
                    f"<Point><coordinates>{lon},{lat},0</coordinates></Point></Placemark>\n")
        f.write("</Document>\n</kml>\n")


# ============================================================================
# Gerador de lotes por grupo
# ============================================================================

class GeradorLotes:
    def __init__(self, saida, grupo, casos, max_palavras):
        self.saida, self.grupo, self.casos = saida, grupo, casos
        self.max_palavras = max_palavras
        self.f = None
        self.n = 0
        self.palavras = 0
        self.car = 0
        self.bytes = 0
        self.arquivos = []

    def _cab_lote(self):
        return (f"LOTE {self.grupo}_{self.n:03d} - {ROTULO_GRUPO.get(self.grupo, self.grupo)}\n"
                f"Caso(s) IPED: {', '.join(self.casos)}\n"
                f"Gerado em {agora()} por {NOME_APP} v{VERSAO}\n"
                "Cada item comeca com '##### ITEM'. Ao citar um fato, informe o ITEM, o CASO e o "
                "ID IPED para conferencia no caso original.\n" + "=" * 78 + "\n\n")

    def _novo(self):
        self.fechar()
        self.n += 1
        caminho = os.path.join(self.saida, f"{self.grupo}_{self.n:03d}.txt")
        self.f = open(caminho, "w", encoding="utf-8", newline="\n")
        cab = self._cab_lote()
        self.f.write(cab)
        self.palavras = palavras_notebook(cab)
        self.car = len(cab)
        self.bytes = len(cab.encode("utf-8"))
        self.arquivos.append(caminho)

    def fechar(self):
        if self.f:
            self.f.close()
            self.f = None

    @staticmethod
    def _cab_item(seq, meta, parte=None):
        suf = f" | PARTE {parte[0]}/{parte[1]}" if parte else ""
        linhas = [f"##### ITEM {seq:06d} | CASO {meta['caso']} | ID IPED {meta['id']}{suf}"]
        for rot, ch in (("Categoria", "categoria"), ("Nome", "nome"), ("Caminho", "caminho"),
                        ("Criado", "criado"), ("Modificado", "modificado"), ("Hash", "hash")):
            if meta.get(ch) and not str(meta[ch]).startswith("1970-01-01"):
                linhas.append(f"{rot}: {meta[ch]}")
        return "\n".join(linhas) + "\n" + "-" * 40 + "\n"

    def adicionar(self, seq, meta, texto):
        cab = self._cab_item(seq, meta, (1, 1))
        cap_pal = self.max_palavras - palavras_notebook(cab) - 80
        cap_car = LOTE_MAX_CARACTERES - len(cab) - 2000
        # palavras <= caracteres: so conta as palavras de quem tem mais caracteres que o limite delas
        cabe = len(texto) <= cap_car and (len(texto) <= cap_pal or palavras_notebook(texto) <= cap_pal)
        partes = [texto] if cabe else dividir_texto(texto, cap_pal, cap_car)
        regs = []
        for i, parte in enumerate(partes, 1):
            bloco = self._cab_item(seq, meta, (i, len(partes)) if len(partes) > 1 else None) \
                + parte.rstrip() + "\n\n"
            pb = palavras_notebook(bloco)
            nc = len(bloco)
            nb = len(bloco.encode("utf-8"))
            if self.f is None or self.palavras + pb > self.max_palavras or self.car + nc > LOTE_MAX_CARACTERES \
                    or self.bytes + nb > LOTE_MAX_BYTES:
                self._novo()
            self.f.write(bloco)
            self.palavras += pb
            self.car += nc
            self.bytes += nb
            regs.append((f"{self.grupo}_{self.n:03d}", i, len(partes), contar_palavras(parte)))
        return regs


# ============================================================================
# Sessao: abre o(s) caso(s), conta itens por grupo e exporta
# ============================================================================

class Sessao:
    def __init__(self, origem, cfg, log=print, status=lambda m: None):
        self.origem = os.path.abspath(origem)
        self.cfg = cfg
        self.log = log
        self.status = status
        self.casos = localizar_casos(self.origem)
        if not self.casos:
            raise ValueError("Nenhum caso IPED encontrado na pasta ORIGEM (procurei por iped\\index).\n"
                             "Selecione a pasta que contem o IPED-SearchApp.exe.")
        self.motor = None
        self.cli = None
        self.caches = {}
        self.nome_caso = {}
        self.cat_chaves = {}       # categoria -> [(fonte, id)]
        self.cat_de = {}           # (fonte,id) -> categoria
        self.com_ocr = set()       # chaves com qualquer texto de OCR (o minimo e aplicado no lote)
        self.marcadores = []
        self.saida_atual = None    # pasta da extracao em andamento (para retomar)
        self.chat_info = {}        # chave -> (CHATS_GRUPOS|CHATS_INDIVIDUAIS|CHATS_STATUS, app, nome)
        self.chat_obs = {}         # chave de chat que nao entra no lote -> motivo
        self.skype_conv = {}       # chave virtual (fonte, id do banco, n) -> conversa lida do banco
        self.skype_de_banco = {}   # chave do banco Skype -> [chaves virtuais]
        self.pdf_conv = {}         # chave virtual (fonte, id do PDF, MARCA_PDF, n) -> conversa do relatorio PDF
        self.pdf_resumo = []       # (caso, arquivo, {app: conversas}, apps ignorados) para o relatorio
        self._raiz_ds = {}         # (fonte, dataSourcePath) -> pasta da evidencia no disco ("" = nao achada)
        self.chat_partes = {}      # chave principal -> [demais itens da mesma conversa]
        self.chat_fora = []        # (chave, categoria, origem, nome, caminho, motivo): vazias e partes unidas
        self.vazias_info = []      # conversas vazias: (chave, categoria, origem, nome, caminho, item com as mensagens)
        self.chat_vazias = set()   # conversas vazias que entram no lote (opcao "descartar chats vazios" desligada)
        self.ocr_por_hash = False  # IPED 4.4: itens com OCR localizados pelo hash do cache

    def abrir(self):
        self.motor = MotorIPED(self.casos, self.cfg.get("pasta_iped", ""), self.cfg.get("memoria", "4G"),
                               self.log)
        self.cli = ClienteIPED(self.motor.iniciar())
        nomes_usados = {}
        for src, caso in self.motor.fontes.items():
            self.caches[src] = CacheTextoIPED(caso)
            nome = os.path.basename(caso)
            nomes_usados[nome] = nomes_usados.get(nome, 0) + 1
            if nomes_usados[nome] > 1:
                nome = f"{nome}#{nomes_usados[nome]}"
            self.nome_caso[src] = nome
            n_ocr, n_tr = self.caches[src].resumo()
            self.log(f"Caso {nome}: cache OCR {n_ocr} textos | transcricoes {n_tr}")
        cats = self.cli.categorias()
        self.log(f"Categorias encontradas: {len(cats)}. Contando itens...")
        for i, c in enumerate(cats, 1):
            self.status(f"Contando categorias {i}/{len(cats)}: {c}")
            if grupo_de(c) is None:
                continue
            try:
                chaves = self.cli.chaves_categoria(c)
            except Exception as e:
                self.log(f"  [aviso] categoria {c}: {e}")
                chaves = []
            if chaves:
                self.cat_chaves[c] = chaves
                for k in chaves:
                    self.cat_de.setdefault(k, c)
        try:
            locais = self.cli.buscar(f'name:"{NOME_MOBILEMERGER}"')
            if locais:
                self.cat_chaves[CAT_MOBILEMERGER] = locais
                for k in locais:
                    self.cat_de[k] = CAT_MOBILEMERGER
                self.log(f"Localizacoes do MobileMerger encontradas: {len(locais)} arquivo(s)")
        except Exception as e:
            self.log(f"  [aviso] busca de localizacoes MobileMerger: {e}")
        try:
            ja = {k for c, ks in self.cat_chaves.items() if grupo_de(c) == "LOCALIZACOES" for k in ks}
            gps = [(k[0], k[1], MARCA_GPS) for k in self.cli.buscar(CONSULTA_GPS) if k not in ja]
            if gps:
                self.cat_chaves[CAT_GPS] = gps
                for k in gps:
                    self.cat_de[k] = CAT_GPS
                self.log(f"Itens com GPS fora das categorias de localizacao (fotos, mensagens de chat...): "
                         f"{len(gps)} - entram tambem em LOCALIZACOES e no KML")
        except Exception as e:
            self.log(f"  [aviso] busca de itens com GPS: {e}")
        self._classificar_chats()
        self._chats_relatorio_pdf()
        try:
            self.com_ocr = set(self.cli.buscar("ocrCharCount:[1 TO *]"))
        except Exception as e:
            self.log(f"  [aviso] consulta de OCR: {e}")
            self.com_ocr = None
        if not self.com_ocr:
            self._ocr_pelo_cache()
        try:
            self.marcadores = self.cli.marcadores()
        except Exception:
            self.marcadores = []
        self.log(f"Itens com texto de OCR no indice: "
                 f"{len(self.com_ocr) if self.com_ocr is not None else 'desconhecido'}")

    def _ocr_pelo_cache(self):
        """IPED 4.4 nao indexa ocrCharCount: localiza os itens pelo MD5 gravado no cache de OCR."""
        hashes = {}
        for cache in self.caches.values():
            if not cache.ocr:
                continue
            try:
                with cache._lock:
                    linhas = cache.ocr.execute("SELECT id, length(trim(text)) FROM ocr WHERE length(trim(text)) > 0").fetchall()
            except sqlite3.Error:
                continue
            for i, n in linhas:
                h = (i or "").split("-child-")[0].lower()
                if re.fullmatch(r"[0-9a-f]{32}", h):
                    hashes[h] = hashes.get(h, 0) + (n or 0)
        if not hashes:
            return
        self.status(f"Localizando {len(hashes)} itens com OCR pelo hash...")
        lista, achados = sorted(hashes), set()
        for i in range(0, len(lista), 60):      # a consulta vai na URL (GET): lotes pequenos
            if i % 6000 == 0:
                self.status(f"Localizando itens com OCR pelo hash: {i}/{len(lista)}")
            try:
                achados.update(self.cli.buscar("md5:(" + " OR ".join(lista[i:i + 60]) + ")"))
            except Exception as e:
                self.log(f"  [aviso] busca de OCR por hash: {e}")
                self.com_ocr = None
                return
        self.com_ocr = achados
        self.ocr_tamanho = hashes
        self.ocr_por_hash = True

    def _classificar_chats(self):
        """Separa cada conversa em grupo, individual ou status e guarda o nome (para ordenar).
        Bancos do Skype que o IPED nao decodificou sao lidos direto: uma conversa por item."""
        chaves = {}
        for c, ks in self.cat_chaves.items():
            if grupo_de(c) == "CHATS":
                for k in ks:
                    chaves.setdefault(k, c)
        if not chaves:
            return
        self.status(f"Classificando {len(chaves)} conversas (grupos, individuais, status)...")
        try:
            skype_iped = bool(self.cli.buscar('contentType:"application/x-skype-conversation"'))
        except Exception:
            skype_iped = False
        uteis = ("name", "path", "contentType", "ext", "parentId", "html:chatId", "html:GroupID",
                 "Communication:Participants", "Communication:isEmpty", "Communication:isGroup", "ufed:IsGroup",
                 "ufed:ChatId", "ufed:ChatType", "ufed:Source", "Conversation:id", "Conversation:Type",
                 "Conversation:Participants:count", "Conversation:messagesCount", "created")

        def ler(kc):
            pr = self.cli.propriedades(kc[0])
            return kc[0], kc[1], {c: pr[c] for c in uteis if c in pr}
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            lidos = list(pool.map(ler, chaves.items()))
        n_skype = 0
        conversas, vazias = {}, []
        for k, cat, props in lidos:
            ct = prop(props, "contentType").lower()
            if "skype" in ct and ("sqlite" in ct or prop(props, "ext").lower() == "db"):
                if skype_iped:      # o IPED ja gerou as conversas como subitens
                    continue
                try:
                    convs, motivo = skype_conversas(self.cli.conteudo(k))
                except Exception as e:
                    convs, motivo = [], f"banco Skype indisponivel: {e}"
                if not convs:
                    self.chat_info[k] = ("CHATS_INDIVIDUAIS", "Skype", prop(props, "name"))
                    self.chat_obs[k] = motivo
                    self.log(f"  [Skype] {prop(props, 'name')} (ID {k[1]}): {motivo}")
                    continue
                virt = []
                for j, cv in enumerate(convs, 1):
                    vk = (k[0], k[1], j)
                    self.skype_conv[vk] = cv
                    self.chat_info[vk] = ("CHATS_GRUPOS" if cv["grupo"] else "CHATS_INDIVIDUAIS", "Skype", cv["nome"])
                    self.cat_de[vk] = cat
                    virt.append(vk)
                self.skype_de_banco[k] = virt
                n_skype += len(virt)
                continue
            tipo = tipo_conversa(props)
            if not tipo:
                continue
            app, nome = nome_conversa(props, cat)
            self.chat_info[k] = (tipo, app, nome)
            cid = id_conversa(props)
            # mesma conversa repartida pelo IPED em varios itens (mesmo banco de origem)
            chave_conv = (prop(props, "parentId"), prop(props, "contentType"), cid) if cid else ("item", k)
            if conversa_vazia(props):
                vazias.append((k, cat, tipo, prop(props, "name"), prop(props, "path"), chave_conv))
                continue
            conversas.setdefault(chave_conv, []).append((k, cat, props))
        n_unidas = 0
        principal = {}
        for chave_conv, itens in conversas.items():
            itens.sort(key=lambda it: it[0][1] if isinstance(it[0][1], int) else str(it[0][1]))
            principal[chave_conv] = itens[0][0]
            if len(itens) < 2:
                continue
            princ = itens[0][0]
            self.chat_partes[princ] = [k for k, _, _ in itens[1:]]
            for k, cat, props in itens[1:]:
                self.chat_fora.append((k, cat, self.chat_info[k][0], prop(props, "name"), prop(props, "path"),
                                       f"parte da mesma conversa (unida ao item ID IPED {princ[1]})"))
                n_unidas += 1
        # conversa vazia cuja conversa tem mensagens em outro item do mesmo banco: aponta esse item
        self.vazias_info = [v[:5] + (principal.get(v[5]),) for v in vazias]
        fora = {x[0] for x in self.chat_fora} | {v[0] for v in vazias}
        cont = {}
        for k, (t, _, _) in self.chat_info.items():
            if k not in fora and k not in self.chat_obs:
                cont[t] = cont.get(t, 0) + 1
        self.log(f"Conversas com mensagens: {cont.get('CHATS_GRUPOS', 0)} em grupo | "
                 f"{cont.get('CHATS_INDIVIDUAIS', 0)} individuais | {cont.get('CHATS_STATUS', 0)} status"
                 f" | vazias (sem mensagens): {len(vazias)} | itens unidos a outra parte da conversa: {n_unidas}"
                 + (f" | Skype lido do banco: {n_skype}" if n_skype else ""))
        self.aplicar_vazias()

    def _arquivo_local(self, src, props):
        """Caminho no disco de um item de evidencia processada como pasta. O caso guarda a pasta da
        evidencia (dataSourcePath, as vezes relativa) e o caminho do item dentro dela (idInDataSource);
        se o caso ou a evidencia foram movidos, procura a mesma subpasta perto do caso e da ORIGEM.
        O tamanho do arquivo tem de ser o do item."""
        ds, rel, tam = prop(props, "dataSourcePath"), prop(props, "idInDataSource"), prop(props, "size")
        if not ds or not rel:
            return None

        def confere(raiz):
            p = os.path.join(raiz, *[c for c in re.split(r"[\\/]+", rel) if c])
            try:
                return p if os.path.isfile(p) and (not tam or str(os.path.getsize(p)) == tam) else None
            except OSError:
                return None
        chave = (src, ds)
        if chave in self._raiz_ds:
            return confere(self._raiz_ds[chave]) if self._raiz_ds[chave] else None
        caso = self.motor.fontes.get(src, "") if self.motor else ""
        comps = [c for c in re.split(r"[\\/]+", ds) if c not in ("", ".", "..")]
        cands = [ds] if os.path.isabs(ds) else []
        cands += [os.path.normpath(os.path.join(b, ds)) for b in (caso, os.path.join(caso, "iped")) if caso]
        bases = []
        for b in (caso, self.origem):
            for _ in range(3):                 # a pasta, a mae e a avo
                if b and b not in bases:
                    bases.append(b)
                b = os.path.dirname(b)
        for b in list(bases):                  # e as subpastas imediatas de cada uma
            try:
                bases += [e.path for e in os.scandir(b) if e.is_dir() and e.path not in bases]
            except OSError:
                pass
        for i in range(len(comps)):            # do caminho inteiro ate so a ultima pasta
            cands += [os.path.join(b, *comps[i:]) for b in bases]
        for raiz in cands:
            if os.path.isdir(raiz) and confere(raiz):
                self._raiz_ds[chave] = raiz
                return confere(raiz)
        self._raiz_ds[chave] = ""
        return None

    def _chats_relatorio_pdf(self):
        """Relatorios PDF (anexo de laudo) com a secao "Redes Sociais": cada conversa de aplicativo
        que o IPED nao decodificou (Snapchat, Threema, TikTok, Facebook...) vira um item de chat.
        Aplicativos que o IPED ja decodificou (ex.: WhatsApp) nao sao lidos do PDF, para nao repetir."""
        pdfs = [k for c, ks in self.cat_chaves.items() if grupo_de(c) == "PDF" for k in ks]
        if not pdfs:
            return
        try:
            import pymupdf
            pymupdf.TOOLS.mupdf_display_errors(False)
        except Exception as e:
            self.log(f"  [aviso] leitura de relatorios PDF indisponivel: {e}")
            return

        def familia(app):
            s = subgrupo_chat("X", app)[2:]
            return "WHATSAPP" if s.startswith("WHATSAPP") else s
        do_iped = {familia(app) for _, app, _ in self.chat_info.values()}
        self.status(f"Procurando relatorios em PDF com conversas de redes sociais ({len(pdfs)} PDFs)...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            lidos = list(pool.map(lambda k: (k, self.cli.propriedades(k)), pdfs))
        novos, n_vazias, fora_do_disco = [], 0, []
        for k, props in lidos:
            arq = self._arquivo_local(k[0], props)
            if not arq:
                if int(prop(props, "size") or 0) >= 10 * 1024 * 1024:
                    fora_do_disco.append(prop(props, "name"))
                continue
            ignorados = set()

            def ignorar(app):
                if familia(app) in do_iped:
                    ignorados.add(app)
                    return True
                return False
            try:
                convs = conversas_relatorio_pdf(arq, ignorar)
            except Exception as e:
                self.log(f"  [aviso] relatorio PDF {prop(props, 'name')}: {e}")
                continue
            if not convs and not ignorados:
                continue
            por_app = {}
            # propriedades do PDF guardadas uma vez: as de um relatorio grande sao enormes (achados de regex)
            mini = {c: props[c] for c in ("name", "path", "hash", "md5", "category", "created", "modified", "size")
                    if c in props}
            mini["category"] = "Conversas do relatorio PDF (Redes Sociais)"
            for n, (app, conta, titulo, cv) in enumerate(convs, 1):
                vk = (k[0], k[1], MARCA_PDF, n)
                tipo, nome, part, corpo = texto_conversa_pdf(cv)
                self.pdf_conv[vk] = {"app": app, "conta": conta, "titulo": titulo, "arquivo": prop(props, "name"),
                                     "cv": cv, "nome": nome, "participantes": part, "corpo": corpo, "props": mini}
                self.chat_info[vk] = (tipo, app, nome)
                self.cat_de[vk] = CAT_PDF_CHATS
                novos.append(vk)
                por_app[app] = por_app.get(app, 0) + 1
                if not cv["msgs"]:
                    n_vazias += 1
                    self.vazias_info.append((vk, CAT_PDF_CHATS, tipo, nome, prop(props, "path"), None))
            self.pdf_resumo.append((self.nome_caso[k[0]], prop(props, "name"), por_app, sorted(ignorados)))
            self.log(f"Relatorio PDF {prop(props, 'name')} (ID IPED {k[1]}): {len(convs)} conversas da secao "
                     f"Redes Sociais" + (" - " + ", ".join(f"{a} {q}" for a, q in por_app.items()) if por_app else "")
                     + (f" | ja decodificados pelo IPED (nao repetidos): {', '.join(sorted(ignorados))}"
                        if ignorados else ""))
        if fora_do_disco:
            self.log(f"  [aviso] {len(fora_do_disco)} PDF(s) grande(s) nao localizado(s) no disco (relatorio com "
                     f"conversas nao verificado): {', '.join(fora_do_disco[:5])}"
                     + (" ..." if len(fora_do_disco) > 5 else ""))
        if novos:
            self.cat_chaves[CAT_PDF_CHATS] = novos
            if n_vazias:
                self.aplicar_vazias()

    def aplicar_vazias(self, so_se_mudou=False):
        """Opcao "Descartar chats vazios" (cfg['descartar_chats_vazios']). Ligada: as conversas vazias
        ficam fora dos lotes e vao para ITENS_DESCARTADOS.csv. Desligada: entram no lote do aplicativo
        com cabecalho e participantes. Desligada, a conversa vazia cujas mensagens estao em outro item
        do mesmo banco (mesma conversa repartida pelo IPED) continua fora: a conversa ja esta no lote."""
        descartar = bool(self.cfg.get("descartar_chats_vazios", True))
        if so_se_mudou and getattr(self, "_vazias_aplicada", None) == descartar:
            return len(self.vazias_info)
        self._vazias_aplicada = descartar
        ids = {v[0] for v in self.vazias_info}
        fora, incluir = [], set()
        for k, cat, tipo, nome, cam, princ in self.vazias_info:
            if descartar:
                fora.append((k, cat, tipo, nome, cam, "conversa vazia (sem mensagens)"))
            elif princ is not None:
                fora.append((k, cat, tipo, nome, cam,
                             f"parte vazia da mesma conversa (as mensagens estao no item ID IPED {princ[1]})"))
            else:
                incluir.add(k)
        # vazias antes das partes unidas, na mesma ordem da v1.1; lista nova invalida o cache
        fora += [x for x in self.chat_fora if x[0] not in ids]
        self.chat_fora, self.chat_vazias = fora, incluir
        if self.vazias_info:
            self.log(f"Chats vazios (sem mensagens): {len(self.vazias_info)} - "
                     + ("descartados (listados em ITENS_DESCARTADOS.csv)" if descartar else
                        f"{len(incluir)} incluidos nos lotes (cabecalho e participantes)"))
        return len(self.vazias_info)

    def _unir_partes(self, chave, props, cat, texto, partes, cfg):
        """Junta os itens em que o IPED repartiu a mesma conversa. As partes se sobrepoem (cada uma
        pode repetir boa parte do historico), entao a uniao e feita mensagem a mensagem, sem repeticao,
        em ordem cronologica."""
        blocos = [(chave, texto)]
        for k in partes:
            try:
                pk = self.cli.propriedades(k)
                t, _, _ = compor_texto(k, pk, "CHATS_INDIVIDUAIS", self.cli, self.caches[k[0]], cfg)
            except Exception as e:
                t = ""
                self.log(f"  [aviso] parte ID IPED {k[1]} da conversa ID {chave[1]}: {e}")
            blocos.append((k, t))
        participantes, msgs, ids_ok = {}, {}, []
        ordem = 0
        for k, t in blocos:
            if not t:
                continue
            ids_ok.append(str(k[1]))
            cab, sep, corpo = t.partition("\n\n")
            if not sep:
                cab, corpo = "", t
            for linha in cab.splitlines():
                if linha.startswith("Participantes: "):
                    for nome in linha[15:].split("; "):
                        participantes.setdefault(nome.strip(), None)
            data, atual = "", None
            for linha in corpo.splitlines():
                md = re.fullmatch(r"=== (.+) ===", linha.strip())
                if md:
                    data, atual = md.group(1), None
                    continue
                if linha.startswith("    ") and atual is not None:
                    atual[1].append(linha)
                    continue
                if not linha.strip():
                    continue
                atual = [linha, []]
                ordem += 1
                chave_msg = (data, linha)
                if chave_msg not in msgs:
                    msgs[chave_msg] = (ordem, atual)
                else:   # mesma mensagem em outra parte: aproveita anexos/OCR que so ela trouxe
                    atual = msgs[chave_msg][1] if not msgs[chave_msg][1][1] else [linha, []]

        def data_iso(d):
            m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", d)
            return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else d
        saida, dia = [], None
        for (data, linha), (ordem_, (l, extras)) in sorted(
                msgs.items(), key=lambda it: (data_iso(it[0][0]), it[0][1][:10], it[1][0])):
            if data != dia:
                saida.append(f"\n=== {data} ===")
                dia = data
            saida.append(l)
            saida.extend(dict.fromkeys(extras))
        n = sum(1 for (d, l) in msgs if "[SISTEMA]" not in l)
        cab = []
        if participantes:
            cab.append("Participantes: " + "; ".join(participantes))
        cab.append(f"Mensagens: {n} (reunidas sem repeticao de {len(ids_ok)} itens do IPED: IDs {', '.join(ids_ok)})")
        return "\n".join(cab) + "\n\n" + "\n".join(saida).strip(), len(ids_ok) - 1

    def fechar(self):
        if self.motor:
            self.motor.parar()

    def filtro(self):
        """Conjunto de chaves permitido por pesquisa/marcador (None = sem restricao)."""
        permitido = None
        q = (self.cfg.get("consulta") or "").strip()
        if q:
            permitido = set(self.cli.buscar(q))
        m = (self.cfg.get("marcador") or "").strip()
        if m:
            u = set(self.cli.chaves_marcador(m))
            permitido = u if permitido is None else permitido & u
        return permitido

    def itens_por_grupo(self, grupos_on=None, permitido=None):
        """{grupo: [(chave, categoria)]} - cada item entra em um unico grupo."""
        vistos, grupos = set(), {}
        for c in sorted(self.cat_chaves, key=lambda x: (ORDEM_GRUPO.get(grupo_de(x), 99), x)):
            g = grupo_de(c)
            if grupos_on is not None and g not in grupos_on and not (
                    g == "CHATS" and set(GRUPOS_CHAT) & set(grupos_on)):
                continue
            for k in self.cat_chaves[c]:
                if k in vistos or (permitido is not None and k[:2] not in permitido):
                    continue
                if g == "CHATS":
                    vistos.add(k)
                    if k in self._chat_fora_set():
                        continue
                    for kk in self.skype_de_banco.get(k, [k]):
                        info = self.chat_info.get(kk)
                        if info is None and kk == k and self.chat_info:
                            continue          # subitem avulso (mensagem/contato do Skype)
                        sub = info[0] if info else "CHATS_INDIVIDUAIS"
                        if grupos_on is None or sub in grupos_on:
                            grupos.setdefault(sub, []).append((kk, c))
                    continue
                if g == "IMAGENS_OCR" and self.com_ocr is not None and k not in self.com_ocr:
                    continue
                vistos.add(k)
                grupos.setdefault(g, []).append((k, c))
        return grupos

    def _chat_fora_set(self):
        if getattr(self, "_fora_cache", (None, None))[0] is not self.chat_fora or \
                len(self._fora_cache[1]) != len(self.chat_fora):
            self._fora_cache = (self.chat_fora, {x[0] for x in self.chat_fora})
        return self._fora_cache[1]

    def contagem(self):
        """Itens por grupo para o painel. Para IMAGENS_OCR usa o minimo de caracteres atual
        (estimativa: na geracao entram tambem OCRs curtos com telefone, CPF, placa etc.)."""
        grupos = self.itens_por_grupo()
        cont = {g: len(v) for g, v in grupos.items()}
        if grupos.get("IMAGENS_OCR") and self.ocr_por_hash:
            minimo = int(self.cfg.get("min_ocr", 10))
            # estimativa pelo tamanho do OCR de cada hash (o item ainda nao foi lido)
            cont["IMAGENS_OCR"] = min(len(grupos["IMAGENS_OCR"]),
                                      sum(1 for n in self.ocr_tamanho.values() if n >= minimo))
        elif grupos.get("IMAGENS_OCR"):
            try:
                acima = set(self.cli.buscar(f"ocrCharCount:[{int(self.cfg.get('min_ocr', 10))} TO *]"))
                cont["IMAGENS_OCR"] = sum(1 for k, _ in grupos["IMAGENS_OCR"] if k in acima)
            except Exception:
                pass
        return cont

    # ---------------------------------------------------------------- exportar
    ARQ_PROGRESSO = "PROGRESSO_EXTRACAO.json"
    _CFG_FIXA = ("min_caracteres", "min_ocr", "deduplicar", "incluir_props", "consulta", "marcador",
                 "descartar_chats_vazios")

    @staticmethod
    def ler_progresso(pasta):
        """Estado gravado por uma extracao (None se a pasta nao for uma extracao do programa)."""
        try:
            with open(os.path.join(pasta, PASTA_CONTROLE, Sessao.ARQ_PROGRESSO), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    @staticmethod
    def _ler_csv(caminho):
        try:
            with open(caminho, encoding="utf-8-sig", newline="") as f:
                linhas = list(csv.reader(f, delimiter=";"))
            return linhas[0], linhas[1:]
        except (OSError, IndexError):
            return None, []

    def _subgrupo_de(self, chave, tipo):
        info = self.chat_info.get(chave)
        return subgrupo_chat(tipo, info[1] if info else "Chat")

    def _separar_por_app(self, grupos, permitido=None):
        """Reparte CHATS_GRUPOS/INDIVIDUAIS/STATUS por aplicativo (um conjunto de lotes por app).
        Subgrupos que so tem conversas vazias/unidas tambem entram, para constar no controle."""
        novos = {}
        for g, itens in grupos.items():
            if g not in GRUPOS_CHAT:
                novos[g] = itens
                continue
            for it in itens:
                novos.setdefault(self._subgrupo_de(it[0], g), []).append(it)
            for k, _, sub, _, _, _ in self.chat_fora:
                if sub == g and (permitido is None or k in permitido):
                    novos.setdefault(self._subgrupo_de(k, g), [])
        return novos

    def exportar(self, destino, grupos_on, progresso=lambda *a: None, cancelado=lambda: False, retomar=None,
                 rotulo=None):
        """Gera os lotes. Com retomar=<pasta de uma extracao interrompida>, preserva as origens ja
        concluidas e continua a partir da origem em que parou. rotulo: caminho do caso na pasta
        GeminiNotebook_<rotulo>_<data> (MultiExtracao: distinto para cada origem)."""
        cfg = self.cfg
        # tamanho dos lotes: lido da configuracao antes de montar os lotes (padrao 200.000; 100.000 a 500.000)
        cfg["max_palavras"] = limitar_palavras_lote(cfg.get("palavras_lote", PALAVRAS_LOTE_PADRAO))
        casos_norm = sorted(os.path.normcase(os.path.abspath(c)) for c in self.casos)
        cab_man = ["seq", "grupo", "lote", "parte", "total_partes", "caso", "id_iped", "categoria", "nome",
                   "caminho", "hash_item", "origem_texto", "palavras", "sha256_texto", "observacao"]
        cab_desc = ["grupo", "caso", "id_iped", "categoria", "nome", "caminho", "motivo"]

        if retomar:
            saida = os.path.abspath(retomar)
            estado = self.ler_progresso(saida)
            if not estado:
                raise ValueError(f"A pasta nao contem uma extracao do {NOME_APP} que possa ser retomada:\n{saida}")
            if estado.get("situacao") == "concluida":
                raise ValueError("Esta extracao ja foi concluida; nao ha o que retomar.")
            if sorted(os.path.normcase(c) for c in estado.get("casos", [])) != casos_norm:
                raise ValueError("A extracao interrompida e de outro caso. Abra na ORIGEM o mesmo caso:\n" +
                                 "\n".join(estado.get("casos", [])))
            if "CHATS" in estado.get("grupos", []):
                raise ValueError("Esta extracao foi feita por uma versao anterior (chats sem separacao em "
                                 "grupos e individuais). Gere uma nova extracao.")
            cfg.update({k: v for k, v in estado.get("cfg", {}).items() if k in self._CFG_FIXA})
            # extracao da v1.1 (sem a opcao): chats vazios eram sempre descartados
            cfg["descartar_chats_vazios"] = estado.get("cfg", {}).get("descartar_chats_vazios", True)
            grupos_on = estado["grupos"]
            estado.setdefault("retomadas", []).append(agora())
        else:
            rotulo = rotulo or rotulo_extracao(self.origem, self.casos, destino)
            base = os.path.join(destino, f"GeminiNotebook_{rotulo}_{datetime.datetime.now():%Y%m%d_%H%M%S}")
            saida, n = base, 1
            while os.path.exists(saida):      # mesma pasta no mesmo segundo: nunca grava por cima
                n += 1
                saida = f"{base}_{n}"
            os.makedirs(os.path.join(saida, PASTA_CONTROLE), exist_ok=False)
            estado = {"programa": f"{NOME_APP} {VERSAO}", "casos": casos_norm,
                      "grupos": sorted(grupos_on, key=lambda g: ORDEM_GRUPO.get(g, 99)), "concluidos": [],
                      "inicio": agora(), "retomadas": [], "situacao": "em andamento",
                      "cfg": {k: cfg.get(k) for k in self._CFG_FIXA}}
        self.saida_atual = saida
        controle = os.path.join(saida, PASTA_CONTROLE)
        arq_estado = os.path.join(controle, self.ARQ_PROGRESSO)

        def salvar_estado():
            tmp = arq_estado + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(estado, f, ensure_ascii=False, indent=2)
            os.replace(tmp, arq_estado)
        salvar_estado()
        self.aplicar_vazias()     # opcao "Descartar chats vazios" em vigor nesta extracao

        permitido = self.filtro()
        itens_por_grupo = self._separar_por_app(self.itens_por_grupo(set(grupos_on), permitido), permitido)
        if not itens_por_grupo:
            if not retomar:   # pasta recem-criada (so o controle): nao deixa pasta vazia no destino
                shutil.rmtree(saida, ignore_errors=True)
                self.saida_atual = None
            raise SemItensParaExportar("Nenhum item para exportar com os grupos/filtros escolhidos.")
        concluidos = [g for g in estado["concluidos"] if g in itens_por_grupo]
        pendentes = [g for g in sorted(itens_por_grupo, key=lambda g: ORDEM_GRUPO.get(g, 99)) if g not in concluidos]

        # registros ja gravados: mantem os das origens concluidas, descarta a origem incompleta
        man_path = os.path.join(controle, "MANIFESTO_ITENS.csv")
        desc_path = os.path.join(controle, "ITENS_DESCARTADOS.csv")
        _, linhas_man = self._ler_csv(man_path) if retomar else (None, [])
        _, linhas_desc = self._ler_csv(desc_path) if retomar else (None, [])
        linhas_man = [l for l in linhas_man if len(l) >= 15 and l[1] in concluidos]
        linhas_desc = [l for l in linhas_desc if len(l) >= 7 and l[0] in concluidos]
        for g in pendentes:
            for n in os.listdir(saida):
                if re.fullmatch(re.escape(g) + r"_\d{3}\.txt", n):
                    os.remove(os.path.join(saida, n))
        vistos, seq, stats = {}, 0, {}
        for l in linhas_man:
            s_item = int(l[0])
            vistos.setdefault(l[13], s_item)
            seq = max(seq, s_item)
        for g in concluidos:
            ml = [l for l in linhas_man if l[1] == g]
            dl = [l for l in linhas_desc if l[0] == g]
            stats[g] = {"candidatos": len(itens_por_grupo[g]), "incluidos": len({(l[0], l[6]) for l in ml}),
                        "sem_texto": sum(1 for l in dl if not l[6].startswith("duplicado")),
                        "duplicados": sum(1 for l in dl if l[6].startswith("duplicado")),
                        "palavras": sum(int(l[12] or 0) for l in ml), "lotes": len({l[2] for l in ml})}
        erros = sum(1 for l in linhas_man if l[14].startswith("texto indisponivel")) + \
            sum(1 for l in linhas_desc if l[6].startswith("texto indisponivel"))
        arquivos = sorted((os.path.join(saida, n) for n in os.listdir(saida)
                           if re.fullmatch(r"([A-Z0-9_]+)_\d{3}\.txt", n) and n.rsplit("_", 1)[0] in concluidos),
                          key=lambda p: (ORDEM_GRUPO.get(os.path.basename(p).rsplit("_", 1)[0], 99), p))

        man = open(man_path, "w", newline="", encoding="utf-8-sig")
        wm = csv.writer(man, delimiter=";")
        wm.writerow(cab_man)
        wm.writerows(linhas_man)
        desc = open(desc_path, "w", newline="", encoding="utf-8-sig")
        wd = csv.writer(desc, delimiter=";")
        wd.writerow(cab_desc)
        wd.writerows(linhas_desc)

        total = sum(len(itens_por_grupo[g]) for g in pendentes)
        feitos = 0
        nomes_casos = [self.nome_caso[s] for s in sorted(self.nome_caso)]
        if retomar:
            self.log(f"Retomando {saida}: origens ja concluidas {', '.join(concluidos) or '(nenhuma)'};"
                     f" faltam {', '.join(pendentes)} ({total} itens)")
        else:
            self.log(f"Exportando {total} itens candidatos -> {saida}")

        def descartar(chave, cat, props, motivo):
            wd.writerow([grupo_atual, self.nome_caso[chave[0]], chave[1], prop(props, "category") or cat,
                         prop(props, "name"), prop(props, "path"), motivo])

        kml = []   # pontos de LOCALIZACOES para o arquivo KML (Google Earth)

        def processar_cronologico(grupo, itens, st, ger):
            """Registros de um grupo cronologico: uma linha por registro, por dia; devolve os
            itens que seguem o caminho normal (ex.: arquivo do MobileMerger)."""
            nonlocal seq, feitos
            registros, normais = [], []
            for i in range(0, len(itens), 60):
                if cancelado():
                    raise InterruptedError("Exportacao cancelada pelo usuario.")
                for chave, cat, props in pool.map(lambda it: (it[0], it[1], self.cli.propriedades(it[0])),
                                                  itens[i:i + 60]):
                    if prop(props, "name").lower() == NOME_MOBILEMERGER:
                        normais.append((chave, cat))
                        continue
                    feitos += 1
                    progresso(feitos, total, f"{grupo}: {feitos}/{total}")
                    reg = registro_gps(props) if chave[2:] == (MARCA_GPS,) else \
                        registro_cronologico(grupo, props)
                    if not reg:
                        st["sem_texto"] += 1
                        descartar(chave, cat, props, "item com GPS sem coordenada valida"
                                  if chave[2:] == (MARCA_GPS,) else "registro sem data e sem conteudo")
                        continue
                    registros.append((reg[0], reg[1], chave, cat, props))
            registros.sort(key=lambda r: (r[0] or "9999", r[1]))
            dias, pendentes_dup = {}, []
            for data, conteudo, chave, cat, props in registros:
                sha = sha256_texto(f"{data}|{conteudo}")
                if cfg["deduplicar"] and sha in vistos:
                    st["duplicados"] += 1
                    if vistos[sha]:
                        descartar(chave, cat, props, f"duplicado (ITEM {vistos[sha]:06d})")
                    else:   # original neste mesmo grupo: o numero do item sai logo abaixo
                        pendentes_dup.append((chave, cat, props, sha))
                    continue
                vistos[sha] = 0
                dias.setdefault(data[:10] if data else "sem data", []).append(
                    (data, conteudo, chave, cat, props, sha))
            varios_casos = len(self.nome_caso) > 1
            for dia, regs in dias.items():
                seq += 1
                linhas = []
                for data, conteudo, chave, cat, props, sha in regs:
                    vistos[sha] = seq
                    ref = f"ID IPED {chave[1]}" + (f", caso {self.nome_caso[chave[0]]}" if varios_casos else "")
                    linhas.append(f"[{data or 'sem data'}] {conteudo} ({ref})")
                    if grupo == "LOCALIZACOES":
                        for lat, lon in coordenadas(props)[:1]:
                            kml.append((lat, lon, data or "sem data", f"{conteudo} ({ref})",
                                        prop(props, "category") or cat))
                meta = {"caso": ", ".join(sorted({self.nome_caso[r[2][0]] for r in regs})),
                        "id": f"em cada linha ({len(regs)} registro{'s' if len(regs) > 1 else ''})",
                        "categoria": ROTULO_GRUPO[grupo],
                        "nome": f"Registros de {dia}"}
                partes = ger.adicionar(seq, meta, "\n".join(linhas))
                st["palavras"] += sum(pt[3] for pt in partes)
                st["incluidos"] += len(regs)
                for data, conteudo, chave, cat, props, sha in regs:
                    wm.writerow([seq, grupo, partes[0][0], 1, len(partes), self.nome_caso[chave[0]], chave[1],
                                 prop(props, "category") or cat, prop(props, "name"), prop(props, "path"), "",
                                 "registro cronologico", contar_palavras(conteudo), sha, ""])
            for chave, cat, props, sha in pendentes_dup:
                descartar(chave, cat, props, f"duplicado (ITEM {vistos[sha]:06d})")
            return normais

        def trabalhar(item):
            chave, cat = item
            props = self.pdf_conv[chave]["props"] if chave in self.pdf_conv else self.cli.propriedades(chave)
            if prop(props, "isDir").lower() == "true":
                return chave, cat, props, "", "", "pasta"
            if chave in self.chat_obs:
                return chave, cat, props, "", "", self.chat_obs[chave]
            cv = self.skype_conv.get(chave)
            if cv:
                cab = [cabecalho_conversa(cv["nome"], base_atual, "Skype", len(cv["participantes"]))]
                if cv["participantes"]:
                    cab.append("Participantes: " + "; ".join(cv["participantes"]))
                cab.append(f"Mensagens: {cv['n_msg']} | Horarios em UTC | Lido diretamente do banco do Skype")
                return chave, cat, props, "\n".join(cab) + "\n\n" + cv["texto"], "skype (banco)", ""
            pc = self.pdf_conv.get(chave)
            if pc:
                c_ = pc["cv"]
                cab = [cabecalho_conversa(pc["nome"], base_atual, pc["app"], len(pc["participantes"]))]
                if pc["participantes"]:
                    cab.append("Participantes: " + "; ".join(pc["participantes"]))
                cab.append(f"Mensagens: {len(c_['msgs'])} | Lido do relatorio PDF {pc['arquivo']}, secao "
                           f"{pc['titulo']}, item {c_['item']}, pagina(s) {c_['pag_ini']}"
                           + (f"-{c_['pag_fim']}" if c_["pag_fim"] != c_["pag_ini"] else ""))
                campos = " | ".join(f"{a}: {b}" for a, b in c_["campos"].items() if b)
                if campos:
                    cab.append(campos)
                texto = "\n".join(cab) + ("\n\n" + pc["corpo"] if pc["corpo"] else
                                          "\n\n(conversa sem mensagens no relatorio)")
                return chave, cat, props, texto, "relatorio PDF (redes sociais)", ""
            if chave in self.chat_vazias:    # opcao "Descartar chats vazios" desligada
                part = props.get("Communication:Participants") or []
                part = [part] if isinstance(part, str) else [str(p) for p in part]
                texto = (f"Participantes: {'; '.join(part)}\n" if part else "") + \
                    "Mensagens: 0 (conversa vazia: o IPED nao encontrou mensagens neste chat)"
                origem, obs = "chat vazio (sem mensagens)", ""
            else:
                texto, origem, obs = compor_texto(chave, props, base_atual, self.cli,
                                                  self.caches[chave[0]], cfg)
            partes = self.chat_partes.get(chave)
            if partes and base_atual in GRUPOS_CHAT:
                texto, n_unidos = self._unir_partes(chave, props, cat, texto, partes, cfg)
                if n_unidos:
                    origem = (origem + f"+{n_unidos} partes unidas").lstrip("+")
            if texto and base_atual in GRUPOS_CHAT:
                _, app, nome = self.chat_info.get(chave, (base_atual, *nome_conversa(props, cat)))
                part = props.get("Communication:Participants") or []
                texto = cabecalho_conversa(nome, base_atual, app,
                                           len(part) if isinstance(part, list) else 1) + "\n" + texto
            return chave, cat, props, texto, origem, obs

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=6)
        try:
            for grupo_atual in pendentes:
                itens = itens_por_grupo[grupo_atual]
                base_atual = grupo_base(grupo_atual)
                if base_atual in GRUPOS_CHAT:     # uma conversa apos a outra, pelo nome
                    itens = sorted(itens, key=lambda it: (
                        self.chat_info.get(it[0], ("", "", ""))[2].casefold(), str(it[0])))
                st = stats.setdefault(grupo_atual, {"candidatos": len(itens), "incluidos": 0,
                                                    "sem_texto": 0, "duplicados": 0, "palavras": 0,
                                                    "lotes": 0})
                ger = GeradorLotes(saida, grupo_atual, nomes_casos, cfg["max_palavras"])
                self.log(f"[{grupo_atual}] {len(itens)} itens candidatos")
                if base_atual in GRUPOS_CHAT:   # vazias e partes unidas: so no controle
                    for k, c_, sub, nome_, cam_, motivo_ in self.chat_fora:
                        if self._subgrupo_de(k, sub) == grupo_atual and (permitido is None or k in permitido):
                            wd.writerow([grupo_atual, self.nome_caso[k[0]], k[1], c_, nome_, cam_, motivo_])
                            st["sem_texto" if motivo_.startswith("conversa vazia") else "duplicados"] += 1
                try:
                    itens_normais = processar_cronologico(grupo_atual, itens, st, ger) \
                        if grupo_atual in GRUPOS_CRONOLOGICOS else itens
                    for i in range(0, len(itens_normais), 60):
                        if cancelado():
                            raise InterruptedError("Exportacao cancelada pelo usuario.")
                        for chave, cat, props, texto, origem, obs in pool.map(trabalhar, itens_normais[i:i + 60]):
                            feitos += 1
                            progresso(feitos, total, f"{grupo_atual}: {feitos}/{total}")
                            if obs.startswith("texto indisponivel"):
                                erros += 1
                                self.log(f"  [aviso] {self.nome_caso[chave[0]]} ID {chave[1]}: {obs}")
                            if len(texto) < cfg["min_caracteres"]:
                                st["sem_texto"] += 1
                                descartar(chave, cat, props, obs or "sem texto")
                                continue
                            sha = sha256_texto(texto)
                            if cfg["deduplicar"]:
                                if sha in vistos:
                                    st["duplicados"] += 1
                                    descartar(chave, cat, props, f"duplicado (ITEM {vistos[sha]:06d})")
                                    continue
                            seq += 1
                            vistos[sha] = seq
                            meta = {"caso": self.nome_caso[chave[0]], "id": chave[1],
                                    "categoria": prop(props, "category") or cat,
                                    "nome": (f"Skype - {self.skype_conv[chave]['nome']} ({prop(props, 'name')})"
                                             if chave in self.skype_conv else
                                             f"{self.pdf_conv[chave]['app']} - {self.pdf_conv[chave]['nome']} "
                                             f"(relatorio {prop(props, 'name')}, p. "
                                             f"{self.pdf_conv[chave]['cv']['pag_ini']})"
                                             if chave in self.pdf_conv else prop(props, "name")),
                                    "caminho": prop(props, "path"),
                                    "criado": prop(props, "created"),
                                    "modificado": prop(props, "modified"),
                                    "hash": "" if grupo_atual in GRUPOS_ESTRUTURADOS
                                    else prop(props, "hash", "md5")}
                            if grupo_atual == "LOCALIZACOES":   # marcadores do MobileMerger no KML
                                for mk in re.finditer(r"\[([^\]]+)\] (-?\d+(?:\.\d+)?), (-?\d+(?:\.\d+)?) \| ([^\n|]*)",
                                                      texto):
                                    kml.append((mk.group(2), mk.group(3), mk.group(1),
                                                f"MobileMerger: {mk.group(4).strip()} (ID IPED {chave[1]})",
                                                meta["categoria"]))
                            for lote, parte, tot, pal in ger.adicionar(seq, meta, texto):
                                st["palavras"] += pal
                                wm.writerow([seq, grupo_atual, lote, parte, tot, meta["caso"], chave[1],
                                             meta["categoria"], meta["nome"], meta["caminho"],
                                             meta["hash"], origem, pal, sha, obs])
                            st["incluidos"] += 1
                finally:
                    ger.fechar()
                    st["lotes"] = len(ger.arquivos)
                    arquivos += ger.arquivos
                    man.flush()
                    desc.flush()
                    self.log(f"[{grupo_atual}] incluidos {st['incluidos']} | sem texto {st['sem_texto']}"
                             f" | duplicados {st['duplicados']} | lotes {st['lotes']}")
                if grupo_atual == "LOCALIZACOES" and kml:
                    gravar_kml(os.path.join(controle, "LOCALIZACOES.kml"), kml,
                               f"Localizacoes - {', '.join(nomes_casos)}")
                    self.log(f"[LOCALIZACOES] {len(kml)} pontos gravados em {PASTA_CONTROLE}\\LOCALIZACOES.kml")
                # origem completa: fica preservada se a extracao for interrompida depois
                estado["concluidos"].append(grupo_atual)
                salvar_estado()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            man.close()
            desc.close()

        with open(os.path.join(controle, "HASHES_SHA256_LOTES.txt"), "w", encoding="utf-8") as fh:
            for a in arquivos:
                fh.write(f"{sha256_arquivo(a)}  {os.path.basename(a)}\n")

        filtros = []
        if cfg.get("consulta"):
            filtros.append(f"pesquisa '{cfg['consulta']}'")
        if cfg.get("marcador"):
            filtros.append(f"marcador '{cfg['marcador']}'")
        larg = max([19] + [len(g) + 1 for g in stats])
        rel = [f"RELATORIO DE EXTRACAO - {NOME_APP} (IPED -> Gemini Notebook)", f"Versao: {VERSAO}",
               f"Operador (usuario do SO): {getpass.getuser()} | Estacao: {platform.node()}",
               f"Inicio: {estado['inicio']} | Fim: {agora()}"]
        if estado.get("retomadas"):
            rel.append(f"Extracao interrompida e retomada em: {', '.join(estado['retomadas'])}")
        rel.append(f"Origem: {self.origem}")
        rel += [f"Caso {self.nome_caso[s]}: {c}" for s, c in sorted(self.motor.fontes.items())]
        rel += [f"Grupos selecionados: {', '.join(sorted(grupos_on, key=lambda g: ORDEM_GRUPO.get(g, 99)))}",
                f"Filtros: {' | '.join(filtros) or '(nenhum)'}"]
        if set(GRUPOS_CHAT) & set(grupos_on):
            n_partes_vazias = len(self.vazias_info) - len(self.chat_vazias)
            rel.append(f"Chats vazios (sem mensagens): {len(self.vazias_info)} no caso - " + (
                "descartados (listados em ITENS_DESCARTADOS.csv)" if cfg.get("descartar_chats_vazios", True) else
                "incluidos nos lotes, so com cabecalho e participantes"
                + (f" ({n_partes_vazias} parte(s) vazia(s) de conversa com mensagens em outro item: "
                   "ITENS_DESCARTADOS.csv)" if n_partes_vazias else "")))
            for caso_, arq_, por_app_, ign_ in self.pdf_resumo:
                rel.append(f"Relatorio PDF {arq_} (caso {caso_}), secao Redes Sociais: "
                           + (", ".join(f"{a} {q} conversa(s)" for a, q in por_app_.items()) or "nenhuma conversa nova")
                           + (f" | nao lidos do PDF (ja decodificados pelo IPED): {', '.join(ign_)}" if ign_ else ""))
        rel += [f"Max. palavras/lote: {cfg['max_palavras']} (contando tambem as separadas por pontuacao) e "
                f"{LOTE_MAX_CARACTERES} caracteres (limite do Gemini Notebook: {LIMITE_PALAVRAS_GEMINI} palavras ou 200 MB)"
                f" | Min. caracteres/item: {cfg['min_caracteres']}"
                f" | Min. caracteres OCR: {cfg.get('min_ocr', 10)} (ou com telefone/CPF/CNPJ/placa/R$/e-mail/PIX)"
                f" | Deduplicacao por conteudo: {'SIM' if cfg['deduplicar'] else 'NAO'}"
                f" | Propriedades em itens estruturados: {'SIM' if cfg.get('incluir_props', True) else 'NAO'}",
                "", f"{'GRUPO':<{larg}}{'CANDIDATOS':>11}{'INCLUIDOS':>11}{'SEM TEXTO':>11}"
                f"{'DUPLICADOS':>11}{'PALAVRAS':>12}{'LOTES':>7}"]
        for g in sorted(stats, key=lambda x: ORDEM_GRUPO.get(x, 99)):
            s = stats[g]
            rel.append(f"{g:<{larg}}{s['candidatos']:>11}{s['incluidos']:>11}{s['sem_texto']:>11}"
                       f"{s['duplicados']:>11}{s['palavras']:>12}{s['lotes']:>7}")
        rel += ["", f"Total de lotes (fontes para o Gemini Notebook): {len(arquivos)}",
                f"Itens com erro de leitura de texto: {erros}"]
        if len(arquivos) > int(cfg.get("limite_fontes", 300)):
            rel.append(f"ATENCAO: {len(arquivos)} lotes excedem {cfg.get('limite_fontes', 300)} fontes por "
                       "notebook; distribua os grupos em mais de um notebook.")
        rel += ["", f"Carregar no Gemini Notebook: os lotes .txt da pasta {saida}",
                f"Nao carregar: a subpasta {PASTA_CONTROLE} (este relatorio, hashes e manifesto).",
                "Hashes SHA-256 dos lotes: HASHES_SHA256_LOTES.txt",
                "Correspondencia item -> lote: MANIFESTO_ITENS.csv",
                "Itens nao incluidos e o motivo: ITENS_DESCARTADOS.csv",
                "Mapa das localizacoes (Google Earth / My Maps): LOCALIZACOES.kml"]
        with open(os.path.join(controle, "RELATORIO_EXTRACAO.txt"), "w", encoding="utf-8") as fr:
            fr.write("\n".join(rel) + "\n")
        estado["situacao"] = "concluida"
        estado["fim"] = agora()
        salvar_estado()
        self.log(f"Concluido: {len(arquivos)} lotes em {saida}")
        return saida, stats, arquivos


# ============================================================================
# MultiExtracao: varias origens (indexacoes) em sequencia, cada uma na sua pasta
# ============================================================================

# Limite de caminho do Windows (MAX_PATH = 260, com o terminador). Dentro da pasta de saida, o caminho
# mais longo e o de um lote ou de controle_da_extracao\PROGRESSO_EXTRACAO.json.tmp (< 60 caracteres);
# "GeminiNotebook_" + "_AAAAMMDD_HHMMSS" + "_N" somam 34.
_MAX_CAMINHO = 259
_RESERVA_DENTRO = 60
_FIXO_NOME = 34


def rotulo_extracao(origem, casos, destino=None):
    """Parte <rotulo> da pasta GeminiNotebook_<rotulo>_<data>: o caminho completo do caso (ou da
    origem, quando ela abre varios casos), com \\ e : trocados por _
    (C:\\Casos\\Celular1\\IPED -> C_Casos_Celular1_IPED). Se a pasta de saida em <destino>
    passaria do limite de caminho do Windows, fica so o final do caminho (as ultimas pastas)."""
    ref = os.path.abspath(casos[0] if len(casos) == 1 else origem)
    partes = [re.sub(r"[^\w.-]+", "_", p).strip("_") for p in re.split(r"[\\/]+", ref)]
    partes = [p for p in partes if p] or ["caso"]
    limite = 160
    if destino:
        limite = max(20, _MAX_CAMINHO - _RESERVA_DENTRO - _FIXO_NOME - len(os.path.abspath(destino)) - 1)
    rot = "_".join(partes)
    if len(rot) > limite:
        fim = partes[-1][-limite:]
        for p in reversed(partes[:-1]):
            if len(p) + 1 + len(fim) > limite:
                break
            fim = f"{p}_{fim}"
        rot = fim
    return rot


def rotulos_distintos(lista, destino=None):
    """lista: [(origem, casos)]. Rotulo de cada origem (caminho completo, ver rotulo_extracao);
    quando dois coincidem (mesma origem duas vezes, ou caminhos encurtados iguais), acrescenta
    _1, _2."""
    out = [rotulo_extracao(o, c, destino) for o, c in lista]
    repetidos, vistos = {r for r in out if out.count(r) > 1}, {}
    for i, r in enumerate(out):
        if r in repetidos:
            vistos[r] = vistos.get(r, 0) + 1
            out[i] = f"{r}_{vistos[r]}"
    return out


def multiextracao(origens, destino, grupos, cfg, log=print, status=lambda m: None,
                  progresso=lambda *a: None, cancelado=lambda: False, sessao=None, ao_abrir=None):
    """Gera os lotes de varias origens, uma apos a outra, todas no mesmo destino (cada uma na sua pasta
    GeminiNotebook_<caminho do caso>_<data>). origens: [(nome exibido, pasta)]. Um caso aberto por vez: o motor do
    IPED da origem anterior e encerrado antes de abrir a seguinte. Uma origem com erro nao interrompe
    as demais; CANCELAR interrompe a origem em andamento (fica retomavel) e as seguintes.
    sessao: sessao ja aberta, reaproveitada se for da mesma pasta. ao_abrir(i, sessao): chamado quando a
    origem i (0 = primeira) esta aberta. Retorna (resultados, sessao que ficou aberta ou None)."""
    lista = []
    for nome, pasta in origens:
        try:
            casos = localizar_casos(pasta)
        except Exception:
            casos = []
        lista.append((nome, os.path.abspath(pasta), casos or [pasta]))
    rotulos = rotulos_distintos([(p, c) for _, p, c in lista], destino)
    resultados, total = [], len(lista)
    for i, ((nome, pasta, _), rot) in enumerate(zip(lista, rotulos)):
        res = {"nome": nome, "pasta": pasta, "saida": None, "lotes": 0, "situacao": ""}
        resultados.append(res)
        if cancelado():
            res["situacao"] = "nao processada (geracao cancelada)"
            continue
        log(f"===== MultiExtracao {i + 1}/{total}: {nome} - {pasta}")
        try:
            if sessao is None or os.path.normcase(sessao.origem) != os.path.normcase(pasta):
                if sessao is not None:
                    sessao.fechar()
                    sessao = None
                status(f"MultiExtracao {i + 1}/{total} - {nome}: abrindo o caso...")
                nova = Sessao(pasta, cfg, log, status)
                try:
                    nova.abrir()
                except BaseException:
                    nova.fechar()
                    raise
                sessao = nova
            if ao_abrir:
                ao_abrir(i, sessao)
            sessao.saida_atual = None
            saida, _, arqs = sessao.exportar(destino, grupos, progresso, cancelado, rotulo=rot)
            res.update(saida=saida, lotes=len(arqs), situacao="concluida")
        except SemItensParaExportar:
            res["situacao"] = "sem itens nas origens de lote marcadas (nenhuma pasta criada)"
            log(f"{nome}: sem itens nas origens de lote marcadas - nenhuma pasta criada")
        except InterruptedError:
            res.update(saida=sessao.saida_atual if sessao else None,
                       situacao="cancelada (as origens de lote concluidas ficam preservadas e podem ser retomadas)")
        except Exception as e:
            res.update(saida=sessao.saida_atual if sessao else None, situacao=f"ERRO: {' '.join(str(e).split())[:300]}")
            log(f"ERRO em {nome}: {e}")
    return resultados, sessao


def resumo_multiextracao(resultados):
    linhas = []
    for r in resultados:
        linhas.append(f"{r['nome']}: {r['pasta']}")
        linhas.append(f"    {r['situacao']}" + (f" - {r['lotes']} lote(s)" if r["situacao"] == "concluida" else ""))
        if r["saida"]:
            linhas.append(f"    -> {os.path.basename(r['saida'])}")
    return "\n".join(linhas)


# ============================================================================
# Interface grafica (visual do IPEDIAR)
# ============================================================================

COR_FUNDO = "#ffffff"
COR_BOTAO = "#5e5e5e"          # botoes cinza com texto ambar (padrao IPEDIAR)
COR_BOTAO_HOVER = "#707070"
COR_DESTAQUE = "#f4b21b"
COR_TITULO = "#b5770e"         # ambar escurecido, legivel sobre o branco
COR_TEXTO = "#1f1f1f"
COR_SUAVE = "#6b6b6b"
COR_BORDA = "#cfcfcf"
COR_LOG = "#f6f6f6"
COR_TEXTO_TELA = "#0f6b3e"      # verde-escuro: textos sobre o mosaico (distinto dos logos cinza, azul e preto)
COR_TEXTO_TELA_CLARO = "#8fbfa3"  # contagem zerada


def iniciar_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    def rret(cv, x1, y1, x2, y2, r, **kw):
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2,
               x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return cv.create_polygon(pts, smooth=True, **kw)

    def icone_origem(cv, x, y):
        cv.create_rectangle(x + 2, y + 6, x + 30, y + 30, fill="#f7c948", outline="")
        cv.create_rectangle(x + 2, y + 3, x + 14, y + 8, fill="#f7c948", outline="")
        cv.create_rectangle(x + 6, y + 9, x + 34, y + 33, fill="#59c3f0", outline="")
        cv.create_rectangle(x + 10, y + 12, x + 38, y + 36, fill="#a77bd9", outline="")
        cv.create_polygon(x + 12, y + 18, x + 46, y + 18, x + 40, y + 40, x + 6, y + 40,
                          fill="#ee8b5a", outline="#b45a3a")

    def icone_destino(cv, x, y):
        cv.create_rectangle(x + 2, y + 6, x + 40, y + 36, fill="#f2a93b", outline="")
        cv.create_rectangle(x + 2, y + 3, x + 16, y + 8, fill="#f2a93b", outline="")
        cv.create_polygon(x + 8, y + 14, x + 46, y + 14, x + 42, y + 38, x + 2, y + 38,
                          fill="#ffc24d", outline="")
        cx, cy = x + 30, y + 30
        for r, c in ((12, "#e04848"), (8, "white"), (4, "#e04848")):
            cv.create_oval(cx - r, cy - r, cx + r, cy + r, fill=c, outline="")
        cv.create_line(cx, cy, cx + 13, cy - 13, fill="#2b2b2b", width=2)

    def icone_lotes(cv, x, y):
        cv.create_rectangle(x + 4, y + 2, x + 30, y + 40, fill="#5b6d8a", outline="")
        cv.create_rectangle(x + 8, y + 6, x + 34, y + 44, fill="#e9eef5", outline="#8a97ab")
        for k in range(5):
            cv.create_line(x + 12, y + 13 + 6 * k, x + 30, y + 13 + 6 * k, fill="#e05a47", width=2)
        cv.create_oval(x + 20, y + 18, x + 40, y + 38, outline="#2d3e50", width=3)
        cv.create_line(x + 37, y + 35, x + 46, y + 44, fill="#2d3e50", width=4)

    class TextoTela:
        """Texto desenhado na tela com a mesma interface de um Label (config(text=, fg=))."""

        def __init__(self, cv, item, tag=None):
            self.cv, self.item, self.tag = cv, item, tag or item

        def config(self, text=None, fg=None):
            if text is not None:
                self.cv.itemconfig(self.tag, text=text)
            if fg is not None:
                self.cv.itemconfig(self.item, fill=fg)

    # contorno branco de 2 px ao redor do texto (legivel sobre os logos escuros do fundo)
    _CONTORNO = tuple((dx, dy) for dx in (-2, -1, 0, 1, 2) for dy in (-2, -1, 0, 1, 2)
                      if (dx, dy) != (0, 0) and abs(dx) + abs(dy) <= 3)
    _n_texto = [0]

    def texto_contornado(cv, x, y, tags=(), **kw):
        """Texto com contorno branco de 2 px, legivel sobre o mosaico de logos.
        Retorna (item principal, tag do grupo com o texto e o contorno)."""
        _n_texto[0] += 1
        tag = f"txt{_n_texto[0]}"
        tags = (tag,) + tuple(tags)
        base = {k: v for k, v in kw.items() if k != "fill"}
        for dx, dy in _CONTORNO:
            cv.create_text(x + dx, y + dy, fill="white", tags=tags, **base)
        return cv.create_text(x, y, tags=tags, **kw), tag

    def texto_painel(cv, x, y, tags=(), **kw):
        """Texto sobre o quadro escuro (sem contorno). Retorna (item, tag)."""
        _n_texto[0] += 1
        tag = f"txt{_n_texto[0]}"
        return cv.create_text(x, y, tags=(tag,) + tuple(tags), **kw), tag

    class BotaoIPEDIAR:
        """Botao desenhado direto na tela de fundo, para o mosaico Extrator4Iped aparecer ao redor."""
        _n = 0

        def __init__(self, cv, x, y, texto, icone, comando, negrito=False, largura=236):
            BotaoIPEDIAR._n += 1
            self.cv, self.tag = cv, f"botao{BotaoIPEDIAR._n}"
            self.comando = comando
            self.ativo = True
            antes = set(cv.find_all())
            self.fundo = rret(cv, x + 1, y + 1, x + largura - 2, y + 61, 10, fill=COR_BOTAO, outline=COR_BOTAO)
            icone(cv, x + 10, y + 9)
            self.rotulo = cv.create_text(x + 70, y + 31, text=texto, anchor="w", fill=COR_DESTAQUE,
                                         font=("Segoe UI", 15, "bold" if negrito else "normal"))
            for item in set(cv.find_all()) - antes:
                cv.addtag_withtag(self.tag, item)
            cv.tag_bind(self.tag, "<Enter>", self._entrar)
            cv.tag_bind(self.tag, "<Leave>", self._sair)
            cv.tag_bind(self.tag, "<Button-1>", lambda e: self.ativo and self.comando())

        def _entrar(self, _):
            if self.ativo:
                self.cv.itemconfig(self.fundo, fill=COR_BOTAO_HOVER)
                self.cv.config(cursor="hand2")

        def _sair(self, _):
            self.cv.itemconfig(self.fundo, fill=COR_BOTAO)
            self.cv.config(cursor="")

        def itemconfig(self, item, **kw):
            self.cv.itemconfig(item, **kw)

        def habilitar(self, sim, texto=None):
            self.ativo = sim
            self.cv.itemconfig(self.rotulo, fill=COR_DESTAQUE if sim else "#b09a66")
            if texto:
                self.cv.itemconfig(self.rotulo, text=texto)

    class App:
        def __init__(self, root):
            self.root = root
            self.cfg = dict(PADRAO, **carregar_config())
            # palavras por lote: chave propria (versoes anteriores gravavam max_palavras = 480000 fixo)
            self.cfg["palavras_lote"] = limitar_palavras_lote(self.cfg.get("palavras_lote", PALAVRAS_LOTE_PADRAO))
            self.cfg["consulta"] = ""     # filtros por pesquisa/marcador nao sao mais oferecidos
            self.cfg["marcador"] = ""
            self.fila = queue.Queue()
            self.sessao = None
            self.destino = ""   # ORIGEM e DESTINO comecam vazios a cada execucao
            self.cancelar = threading.Event()
            self.ocupado = False
            self.exportando = False
            self.var_grupo = {}
            self.lbl_qtd = {}
            self.origens = []           # [{"nome", "pasta", "casos", "var", "sub", "tag", "botao"...}]
            self.sessao_origem = None   # origem cuja sessao (caso aberto) esta em self.sessao
            self._seq_origem = 1
            self._montar()
            self.root.after(120, self._bombear)
            self.root.protocol("WM_DELETE_WINDOW", self._fechar)

        # ------------------------------------------------------------ layout
        def _montar(self):
            r = self.root
            r.title(f"{NOME_APP} v{VERSAO}")
            try:
                r.iconbitmap(default=caminho_recurso("icone.ico"))  # 🕵️ detetive com lupa
            except tk.TclError:
                pass
            r.geometry("1200x720")         # tamanho ao sair do modo maximizado
            r.minsize(1200, 680)
            try:
                r.state("zoomed")          # abre maximizada
            except tk.TclError:
                pass
            r.configure(bg=COR_FUNDO)

            menu = tk.Menu(r)
            m_ini = tk.Menu(menu, tearoff=0)
            m_ini.add_command(label="Origem (caso IPED)...", command=self.escolher_origem)
            m_ini.add_command(label="MultiExtração: adicionar origem...", command=self.adicionar_origem)
            m_ini.add_command(label="Destino dos lotes...", command=self.escolher_destino)
            m_ini.add_separator()
            m_ini.add_command(label="Gerar lotes", command=self.gerar)
            m_ini.add_command(label="Cancelar geração", command=self.cancelar.set)
            m_ini.add_command(label="Retomar extração interrompida...", command=self.retomar_dialogo)
            m_ini.add_command(label="Abrir pasta de destino", command=self.abrir_destino)
            m_ini.add_separator()
            m_ini.add_command(label="Sair", command=self._fechar)
            menu.add_cascade(label="Iniciar", menu=m_ini)
            m_cfg = tk.Menu(menu, tearoff=0)
            m_cfg.add_command(label="Parâmetros dos lotes e filtros...", command=self.configuracoes)
            m_cfg.add_command(label="Marcar todas as origens", command=lambda: self._marcar_todos(True))
            m_cfg.add_command(label="Desmarcar todas as origens", command=lambda: self._marcar_todos(False))
            m_cfg.add_command(label="Restaurar seleção padrão", command=self._marcar_padrao)
            menu.add_cascade(label="Configurações", menu=m_cfg)
            m_aj = tk.Menu(menu, tearoff=0)
            m_aj.add_command(label="Como usar", command=self.ajuda)
            m_aj.add_command(label="Sobre", command=self.sobre)
            menu.add_cascade(label="Ajuda", menu=m_aj)
            r.config(menu=menu)

            st = ttk.Style()
            try:
                st.theme_use("clam")
            except tk.TclError:
                pass
            st.configure("IPEDIAR.Horizontal.TProgressbar", troughcolor="#e4e4e4",
                         background=COR_DESTAQUE, bordercolor=COR_FUNDO, lightcolor=COR_DESTAQUE,
                         darkcolor=COR_DESTAQUE)

            # area principal: tela com o mosaico Extrator4Iped ao fundo; botoes e caminhos desenhados nela
            # divisoria arrastavel: a parte de baixo (progresso + log) pode ser aumentada
            divisor = tk.PanedWindow(r, orient="vertical", bg="#c8c8c8", sashwidth=7, sashrelief="raised",
                                     sashcursor="sb_v_double_arrow", bd=0, opaqueresize=True)
            divisor.pack(fill="both", expand=True)
            tela = tk.Canvas(divisor, bg=COR_FUNDO, highlightthickness=0, height=530)
            divisor.add(tela, minsize=530, stretch="always")
            self.tela = tela
            try:
                self.img_fundo = tk.PhotoImage(file=caminho_recurso("fundo_extrator.png"))
                tela.create_image(0, 0, image=self.img_fundo, anchor="nw")
            except (tk.TclError, OSError):
                self.img_fundo = None
            self.lbl_origem = tk.StringVar(value="")
            self.lbl_destino = tk.StringVar(value=self.destino)
            self.lbl_casos = tk.StringVar(value="")
            x0, y0, passo, larg = 12, 24, 88, 236
            x_txt = x0 + larg + 14
            caminhos = []   # (itens de texto, funcao que redesenha a faixa) - largura acompanha o quadro
            self._caminhos = caminhos
            self._larg_caminho = 272
            # coluna de botoes em linhas (ORIGEM, MultiExtracao, ORIGEM 2..N, DESTINO, GERAR LOTES). Cada
            # linha tem uma tag; com muitas origens a coluna rola (barra entre a coluna e o quadro)
            COL = "coluna_esq"
            self._linhas = []          # [{"tag", "altura", "y" (topo na tela)}] na ordem da tela
            self._rolagem = 0
            self._y0_coluna = y0
            self._altura_coluna = 0

            def nova_linha(tag, altura, y, pos=None):
                linha = {"tag": tag, "altura": altura, "y": y}
                self._linhas.insert(len(self._linhas) if pos is None else pos, linha)
                return linha
            self._nova_linha = nova_linha

            def botao_linha(tag, y, texto, icone, cmd, negrito=False):
                bt = BotaoIPEDIAR(tela, x0, y, texto, icone, cmd, negrito=negrito, largura=larg)
                tela.addtag_withtag(tag, bt.tag)
                tela.addtag_withtag(COL, bt.tag)
                return bt
            self._botao_linha = botao_linha

            def faixa_caminho(y, var, sub, tags):
                """Caminho em ambar sobre faixa cinza-escura, a direita do botao."""
                faixa = tela.create_rectangle(0, 0, 0, 0, fill=COR_BOTAO, outline="#4a4a4a", state="hidden",
                                              tags=tags)
                i1, _ = texto_painel(tela, x_txt + 8, y + 6, tags=tags, anchor="nw", width=self._larg_caminho,
                                     fill=COR_DESTAQUE, font=("Segoe UI", 9, "bold"), text=var.get())
                itens_faixa = [i1]
                if sub is not None:
                    i2, _ = texto_painel(tela, x_txt + 8, y + 44, tags=tags, anchor="nw",
                                         width=self._larg_caminho, fill="#e0e0e0", font=("Segoe UI", 8),
                                         text=sub.get())
                    itens_faixa.append(i2)

                def ajustar_faixa(*_, f=faixa, itens=itens_faixa, vars_=(var, sub)):
                    if not tela.find_withtag(f):      # linha removida
                        return
                    for item, v in zip(itens, vars_):
                        tela.itemconfig(item, text=v.get() if v is not None else "")
                    if len(itens) > 1 and tela.itemcget(itens[0], "text"):
                        # linha "N caso(s)" logo abaixo do caminho (1 ou 2 linhas)
                        x_sub = tela.coords(itens[1])[0]
                        tela.coords(itens[1], x_sub, tela.bbox(itens[0])[3] + 3)
                    caixas = [tela.bbox(i) for i in itens if tela.itemcget(i, "text")]
                    if not caixas:
                        tela.itemconfig(f, state="hidden")
                        return
                    x1 = min(c[0] for c in caixas) - 8
                    y1 = min(c[1] for c in caixas) - 5
                    x2 = max(c[2] for c in caixas) + 8
                    y2 = max(c[3] for c in caixas) + 5
                    tela.coords(f, x1, y1, x2, y2)
                    tela.itemconfig(f, state="normal")
                    tela.tag_lower(f, itens[0])
                traces = [(var, var.trace_add("write", ajustar_faixa))]
                if sub is not None:
                    traces.append((sub, sub.trace_add("write", ajustar_faixa)))
                ajustar_faixa()
                registro = (itens_faixa, ajustar_faixa)
                caminhos.append(registro)
                return registro, traces
            self._faixa_caminho = faixa_caminho

            # ORIGEM (a primeira; e o caso aberto para a contagem do quadro)
            y = y0
            nova_linha("linha_origem1", 72, y)
            self.bt_origem = botao_linha("linha_origem1", y, "ORIGEM", icone_origem, self.escolher_origem)
            faixa_caminho(y, self.lbl_origem, self.lbl_casos, ("linha_origem1", COL))
            self.origens.append({"nome": "ORIGEM", "pasta": "", "casos": [], "var": self.lbl_origem,
                                 "sub": self.lbl_casos, "tag": "linha_origem1", "botao": self.bt_origem})
            # botao pequeno MultiExtracao: acrescenta ORIGEM 2, ORIGEM 3...
            y += 72
            nova_linha("linha_multi", 44, y)
            fundo_multi = rret(tela, x0 + 1, y + 1, x0 + 190, y + 28, 8, fill=COR_BOTAO, outline=COR_BOTAO,
                               tags=("bt_multi", "linha_multi", COL))
            tela.create_text(x0 + 14, y + 14.5, text="+  MultiExtração", anchor="w", fill=COR_DESTAQUE,
                             font=("Segoe UI", 10, "bold"), tags=("bt_multi", "linha_multi", COL))
            tela.tag_bind("bt_multi", "<Enter>", lambda e: (tela.itemconfig(fundo_multi, fill=COR_BOTAO_HOVER),
                                                            tela.config(cursor="hand2")))
            tela.tag_bind("bt_multi", "<Leave>", lambda e: (tela.itemconfig(fundo_multi, fill=COR_BOTAO),
                                                            tela.config(cursor="")))
            tela.tag_bind("bt_multi", "<Button-1>", lambda e: self.adicionar_origem())
            # DESTINO e GERAR LOTES
            y += 44
            nova_linha("linha_destino", passo, y)
            self.bt_destino = botao_linha("linha_destino", y, "DESTINO", icone_destino, self.escolher_destino)
            faixa_caminho(y, self.lbl_destino, None, ("linha_destino", COL))
            y += passo
            nova_linha("linha_gerar", 70, y)
            self.bt_gerar = botao_linha("linha_gerar", y, "GERAR LOTES", icone_lotes, self.gerar, negrito=True)
            self.bt_gerar.habilitar(False)

            # painel das origens dos lotes: quadro cinza-escuro como os botoes, textos em ambar
            x_painel = x_txt + 290 + 18
            fonte_lin = ("Segoe UI", 9)
            borda = tela.create_rectangle(x_painel, y0, x_painel + 600, y0 + 400, fill=COR_BOTAO,
                                          outline="#4a4a4a", width=2)
            titulo_quadro, _ = texto_painel(tela, x_painel + 14, y0 + 14, anchor="nw", tags=("quadro_fixo",),
                                            text="ORIGENS DOS LOTES",
                             fill=COR_DESTAQUE, font=("Segoe UI", 11, "bold"))
            col_arq = [texto_painel(tela, 0, y0 + 46, anchor="nw", text="arquivo gerado", fill=COR_DESTAQUE,
                                        font=("Segoe UI", 8))]
            col_qtd = [texto_painel(tela, 0, y0 + 46, anchor="ne", text="itens", fill=COR_DESTAQUE,
                                        font=("Segoe UI", 8))]
            self._hdr_itens = col_qtd[0][0]   # "itens (ORIGEM 2)": de qual origem e a contagem
            # barra de rolagem da coluna de botoes, entre a coluna e o quadro (so aparece quando precisa)
            self.barra_col = tk.Scrollbar(tela, orient="vertical", command=self._rolar_cmd)
            self._id_barra = tela.create_window(x_painel - 21, 0, window=self.barra_col, anchor="nw",
                                                state="hidden", tags=("quadro_fixo",))
            # passo de 24 px (25 na v1.1): a subopcao dos chats vazios cabe sem aumentar o quadro
            PASSO_LIN, ALT_OPC, Y_LIN1 = 24, 21, y0 + 66
            k_ult_chat = max(k for k, (cod, _, _) in enumerate(GRUPOS) if cod in GRUPOS_CHAT)

            def y_linha(k):
                return Y_LIN1 + k * PASSO_LIN + (ALT_OPC if k > k_ult_chat else 0)
            for k, (cod, rot, padrao) in enumerate(GRUPOS):
                y = y_linha(k)
                v = tk.BooleanVar(value=self.cfg.get("grupos", {}).get(cod, padrao))
                self.var_grupo[cod] = v
                tag = f"origem_{cod}"
                tela.create_rectangle(x_painel + 14, y + 2, x_painel + 29, y + 17, outline=COR_DESTAQUE,
                                      fill="#3c3c3c", tags=(tag, "quadro_fixo"))
                marca = tela.create_text(x_painel + 21.5, y + 9.5, text="", fill=COR_DESTAQUE,
                                         font=("Segoe UI Symbol", 10, "bold"), tags=(tag, "quadro_fixo"))
                texto_painel(tela, x_painel + 38, y + 10, anchor="w", text=rot, fill=COR_DESTAQUE,
                                 font=fonte_lin, tags=(tag, "quadro_fixo"))
                col_arq.append(texto_painel(tela, 0, y + 10, anchor="w", text=arq_exemplo(cod),
                                                fill=COR_DESTAQUE, font=("Consolas", 9)))
                qtd, tag_qtd = texto_painel(tela, 0, y + 10, anchor="e", text="–", fill=COR_DESTAQUE,
                                                font=("Consolas", 9, "bold"))
                col_qtd.append((qtd, tag_qtd))
                self.lbl_qtd[cod] = TextoTela(tela, qtd, tag_qtd)

                def desenhar(*_, m=marca, var=v):
                    tela.itemconfig(m, text="✔" if var.get() else "")
                v.trace_add("write", desenhar)
                desenhar()
                tela.tag_bind(tag, "<Button-1>", lambda e, var=v: var.set(not var.get()))
                tela.tag_bind(tag, "<Enter>", lambda e: tela.config(cursor="hand2"))
                tela.tag_bind(tag, "<Leave>", lambda e: tela.config(cursor=""))

            # subopcao dos chats vazios, recuada sob as linhas de chat (vale para todos os aplicativos)
            y_opc = y_linha(k_ult_chat) + PASSO_LIN - 2
            RECUO = 24
            self.var_vazias = tk.BooleanVar(value=bool(self.cfg.get("descartar_chats_vazios", True)))
            tag = "opcao_chats_vazios"
            xb = x_painel + 14 + RECUO
            tela.create_rectangle(xb, y_opc + 2, xb + 15, y_opc + 17, outline=COR_DESTAQUE,
                                  fill="#3c3c3c", tags=(tag, "quadro_fixo"))
            marca_vazias = tela.create_text(xb + 7.5, y_opc + 9.5, text="", fill=COR_DESTAQUE,
                                            font=("Segoe UI Symbol", 10, "bold"), tags=(tag, "quadro_fixo"))
            ROTULO_VAZIAS = "Descartar chats vazios"
            texto_painel(tela, xb + 24, y_opc + 10, anchor="w", text=ROTULO_VAZIAS, fill=COR_DESTAQUE,
                         font=fonte_lin, tags=(tag, "quadro_fixo"))
            arq_vazias, tag_arq_vazias = texto_painel(tela, 0, y_opc + 10, anchor="w", text="",
                                                      fill=COR_DESTAQUE, font=("Consolas", 9))
            col_arq.append((arq_vazias, tag_arq_vazias))
            qtd_vazias, tag_qtd_vazias = texto_painel(tela, 0, y_opc + 10, anchor="e", text="–",
                                                      fill=COR_DESTAQUE, font=("Consolas", 9, "bold"))
            col_qtd.append((qtd_vazias, tag_qtd_vazias))
            self.lbl_vazias = TextoTela(tela, qtd_vazias, tag_qtd_vazias)

            def desenhar_vazias(*_):
                sim = self.var_vazias.get()
                tela.itemconfig(marca_vazias, text="✔" if sim else "")
                # onde as conversas vazias vao parar
                tela.itemconfig(arq_vazias, text="ITENS_DESCARTADOS.csv" if sim else "no lote do aplicativo")
            self.var_vazias.trace_add("write", desenhar_vazias)
            self.var_vazias.trace_add("write", self._mudou_vazias)
            desenhar_vazias()
            tela.tag_bind(tag, "<Button-1>", lambda e: self.var_vazias.set(not self.var_vazias.get()))
            tela.tag_bind(tag, "<Enter>", lambda e: tela.config(cursor="hand2"))
            tela.tag_bind(tag, "<Leave>", lambda e: tela.config(cursor=""))

            filtro, tag_filtro = texto_painel(tela, x_painel + 14, y_linha(len(GRUPOS) - 1) + PASSO_LIN + 8,
                                                  anchor="nw", tags=("quadro_fixo",), text="", fill=COR_DESTAQUE, font=("Segoe UI", 8),
                                                  width=480)
            self.lbl_filtro = TextoTela(tela, filtro, tag_filtro)

            from tkinter import font as tkfont
            larg_rotulo = max([tkfont.Font(font=fonte_lin).measure(rot) for _, rot, _ in GRUPOS] +
                              [RECUO + tkfont.Font(font=fonte_lin).measure(ROTULO_VAZIAS)])
            larg_arq = max(tkfont.Font(font=("Consolas", 9)).measure(t) for t in
                           [arq_exemplo(cod) for cod, _, _ in GRUPOS] + ["ITENS_DESCARTADOS.csv",
                                                                       "no lote do aplicativo"])
            larg_qtd = tkfont.Font(font=("Consolas", 9, "bold")).measure("000.000")
            # colunas compactas, com espacamento fixo; o quadro termina logo depois de "itens"
            ESPACO_COLUNAS = 40
            x_arq = x_painel + 38 + larg_rotulo + ESPACO_COLUNAS
            x_qtd = x_arq + larg_arq + ESPACO_COLUNAS + larg_qtd
            x2_quadro = x_qtd + 16
            topo_caixa1 = Y_LIN1 + 2
            fundo_ultima = y_linha(len(GRUPOS) - 1) + 17

            largura_quadro = x2_quadro - x_painel
            deslocamento = [0]   # quanto o quadro ja foi deslocado para a direita

            def ajustar(ev=None):
                # quadro alinhado a borda direita da janela (sem invadir os caminhos a esquerda)
                largura_tela = ev.width if ev is not None else tela.winfo_width()
                desl = max(0, largura_tela - 12 - largura_quadro - x_painel)
                tela.move("quadro_fixo", desl - deslocamento[0], 0)
                deslocamento[0] = desl
                # caminhos de ORIGEM/DESTINO usam todo o espaco ate o quadro (uma linha quando cabe)
                largura_caminho = max(272, x_painel + desl - (x_txt + 8) - 46)   # espaco para a barra
                self._larg_caminho = largura_caminho
                for itens_c, redesenhar in caminhos:
                    for i in itens_c:
                        tela.itemconfig(i, width=largura_caminho)
                    redesenhar()
                # mesma distancia titulo -> 1a caixa e ultima caixa (ou linha de filtros) -> borda
                folga = topo_caixa1 - tela.bbox(titulo_quadro)[3]
                fim = fundo_ultima
                if tela.itemcget(filtro, "text"):
                    fim = max(fim, tela.bbox(filtro)[3])
                tela.coords(borda, x_painel + desl, y0, x2_quadro + desl, fim + folga)
                for alvo, coluna in ((x_arq + desl, col_arq), (x_qtd + desl, col_qtd)):
                    for item, tag in coluna:
                        tela.move(tag, alvo - tela.coords(item)[0], 0)
            self._ajustar_quadro = ajustar
            self._x_quadro = lambda: x_painel + deslocamento[0]

            def ao_redimensionar(ev):
                ajustar(ev)
                tela.itemconfig(self._id_barra, height=max(ev.height, 1))
                self._atualizar_barra()
            tela.bind("<Configure>", ao_redimensionar)
            # roda do mouse sobre a coluna de botoes
            tela.bind("<MouseWheel>", lambda e: e.x < self._x_quadro() - 4 and
                      self._rolar_para(self._rolagem - int(e.delta / 120 * 44)))
            self._relayout()
            self._atualizar_filtro()

            inferior = tk.Frame(divisor, bg=COR_FUNDO)
            divisor.add(inferior, minsize=110, stretch="never")
            base = tk.Frame(inferior, bg=COR_FUNDO)
            base.pack(fill="x", padx=12, pady=(6, 4))
            self.barra = ttk.Progressbar(base, style="IPEDIAR.Horizontal.TProgressbar", mode="determinate")
            self.barra.pack(fill="x")
            self.lbl_status = tk.Label(base, text="Selecione a ORIGEM (pasta do caso processado pelo IPED/IPEDIAR).",
                                       bg=COR_FUNDO, fg=COR_SUAVE, font=("Segoe UI", 9), anchor="w")
            self.lbl_status.pack(fill="x", pady=(2, 0))
            flog = tk.Frame(inferior, bg=COR_FUNDO)
            flog.pack(fill="both", expand=True, padx=12, pady=(0, 10))
            self.txt_log = tk.Text(flog, height=7, bg=COR_LOG, fg="#2b2b2b", insertbackground="black",
                                   font=("Consolas", 9), relief="solid", bd=1, highlightthickness=0,
                                   wrap="word")
            sb = tk.Scrollbar(flog, command=self.txt_log.yview)
            self.txt_log.configure(yscrollcommand=sb.set)
            self.txt_log.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")

        # -------------------------------------------------------- infraestrutura
        def log(self, msg):
            self.fila.put(("log", f"[{datetime.datetime.now():%H:%M:%S}] {msg}"))

        def status(self, msg):
            self.fila.put(("status", msg))

        def na_ui(self, fn):
            self.fila.put(("call", fn))

        def _bombear(self):
            try:
                while True:
                    tipo, v = self.fila.get_nowait()
                    if tipo == "log":
                        self.txt_log.insert("end", v + "\n")
                        self.txt_log.see("end")
                    elif tipo == "status":
                        self.lbl_status.config(text=v)
                    elif tipo == "call":
                        v()
            except queue.Empty:
                pass
            self.root.after(120, self._bombear)

        def em_segundo_plano(self, fn):
            if self.ocupado:
                messagebox.showinfo("Aguarde", "Há uma operação em andamento.")
                return

            def run():
                self.ocupado = True
                try:
                    fn()
                except InterruptedError as e:
                    self.log(str(e))
                    self.status(str(e))
                except Exception as e:
                    self.log(f"ERRO: {e}")
                    self.status("Erro - veja o log.")
                    msg = str(e)
                    self.na_ui(lambda: messagebox.showerror("Erro", msg[:1500]))
                finally:
                    self.ocupado = False
            threading.Thread(target=run, daemon=True).start()

        # ------------------------------------------------ coluna de botoes (rolagem)
        def _relayout(self):
            """Reposiciona as linhas da coluna de botoes (apos incluir/remover origem ou rolar)."""
            y = self._y0_coluna
            for ln in self._linhas:
                alvo = y - self._rolagem
                if alvo != ln["y"]:
                    self.tela.move(ln["tag"], 0, alvo - ln["y"])
                    ln["y"] = alvo
                y += ln["altura"]
            self._altura_coluna = y + 6
            self._atualizar_barra()

        def _atualizar_barra(self):
            vis = self.tela.winfo_height()
            if vis <= 1:
                return
            total = self._altura_coluna
            if total <= vis:
                self.tela.itemconfig(self._id_barra, state="hidden")
                if self._rolagem:
                    self._rolagem = 0
                    self._relayout()
                return
            if self._rolagem > total - vis:
                self._rolagem = total - vis
                self._relayout()
                return
            self.tela.itemconfig(self._id_barra, state="normal")
            self.barra_col.set(self._rolagem / total, (self._rolagem + vis) / total)

        def _rolar_para(self, novo):
            maximo = max(0, self._altura_coluna - self.tela.winfo_height())
            novo = int(min(max(0, novo), maximo))
            if novo != self._rolagem:
                self._rolagem = novo
                self._relayout()

        def _rolar_cmd(self, acao, valor, unidade=None):
            vis = self.tela.winfo_height()
            if acao == "moveto":
                self._rolar_para(float(valor) * self._altura_coluna)
            elif unidade == "pages":
                self._rolar_para(self._rolagem + int(valor) * vis * 0.9)
            else:
                self._rolar_para(self._rolagem + int(valor) * 44)

        def _mostrar_linha(self, tag):
            """Rola a coluna ate a linha ficar visivel."""
            for ln in self._linhas:
                if ln["tag"] == tag:
                    vis = self.tela.winfo_height()
                    if ln["y"] < 0:
                        self._rolar_para(self._rolagem + ln["y"] - 8)
                    elif ln["y"] + ln["altura"] > vis:
                        self._rolar_para(self._rolagem + ln["y"] + ln["altura"] - vis + 8)
                    return

        # ------------------------------------------------------ MultiExtracao
        def _atualizar_cabecalho_itens(self):
            """Com varias origens, o cabecalho da contagem diz de qual origem ela e."""
            varias = sum(1 for o in self.origens if o["pasta"]) > 1 or (
                self.sessao_origem is not None and self.sessao_origem is not self.origens[0])
            nome = self.sessao_origem["nome"] if self.sessao_origem is not None and self.sessao else ""
            self.tela.itemconfig(self._hdr_itens, text=f"itens ({nome})" if varias and nome else "itens")

        def adicionar_origem(self):
            if self.exportando or self.ocupado:
                messagebox.showinfo("Aguarde", "Há uma operação em andamento.")
                return
            if len(self.origens) >= 50:
                messagebox.showinfo("MultiExtração", "Limite de 50 origens.")
                return
            tela = self.tela
            self._seq_origem += 1
            tag = f"linha_origem_x{self._seq_origem}"
            nome = f"ORIGEM {len(self.origens) + 1}"
            pos = next(i for i, ln in enumerate(self._linhas) if ln["tag"] == "linha_destino")
            y = self._linhas[pos]["y"]           # nasce no lugar do DESTINO; o _relayout acomoda o resto
            self._nova_linha(tag, 88, y, pos)
            o = {"nome": nome, "pasta": "", "casos": [], "var": tk.StringVar(value=""),
                 "sub": tk.StringVar(value=""), "tag": tag}
            o["botao"] = self._botao_linha(tag, y, nome, icone_origem, lambda: self.escolher_origem_extra(o))
            o["faixa"], o["traces"] = self._faixa_caminho(y, o["var"], o["sub"], (tag, "coluna_esq"))
            # X no canto do botao: remove esta origem
            tx = f"{tag}_remover"
            x0 = tela.coords(o["botao"].rotulo)[0] - 70
            tela.create_text(x0 + 236 - 15, y + 13, text="✕", fill=COR_DESTAQUE, font=("Segoe UI", 10, "bold"),
                             tags=(tx, tag, "coluna_esq"))
            tela.tag_bind(tx, "<Enter>", lambda e: tela.config(cursor="hand2"))
            tela.tag_bind(tx, "<Leave>", lambda e: tela.config(cursor=""))
            tela.tag_bind(tx, "<Button-1>", lambda e: self.remover_origem(o))
            self.origens.append(o)
            self._relayout()
            self._mostrar_linha(tag)
            self.root.after(60, lambda: self.escolher_origem_extra(o))

        def remover_origem(self, o):
            if self.exportando or self.ocupado:
                messagebox.showinfo("Aguarde", "Há uma operação em andamento.")
                return
            if o not in self.origens:
                return
            if o["pasta"] and not messagebox.askyesno("MultiExtração", f"Remover a {o['nome']}?\n\n{o['pasta']}"):
                return
            for v, t in o.get("traces", []):
                try:
                    v.trace_remove("write", t)
                except tk.TclError:
                    pass
            if o.get("faixa") in self._caminhos:
                self._caminhos.remove(o["faixa"])
            self.tela.delete(o["tag"])
            self._linhas = [ln for ln in self._linhas if ln["tag"] != o["tag"]]
            self.origens.remove(o)
            for i, oo in enumerate(self.origens[1:], 2):       # renumera ORIGEM 2, 3...
                oo["nome"] = f"ORIGEM {i}"
                self.tela.itemconfig(oo["botao"].rotulo, text=oo["nome"])
            self._relayout()
            if self.sessao_origem is o:      # o caso aberto era desta origem: volta para a ORIGEM
                self._trocar_para_origem1()
            self._atualizar_cabecalho_itens()

        def escolher_origem_extra(self, o):
            if self.exportando or self.ocupado:
                messagebox.showinfo("Aguarde", "Há uma operação em andamento.")
                return
            if o not in self.origens:
                return
            pasta = filedialog.askdirectory(title=f"{o['nome']} - pasta do caso IPED (ou pasta com vários casos)",
                                            initialdir=self.cfg.get("ultima_origem", ""))
            if not pasta:
                return
            casos = self._validar_origem(os.path.abspath(pasta), o)
            if not casos:
                return
            pasta = os.path.abspath(pasta)
            self.cfg["ultima_origem"] = os.path.dirname(pasta)
            salvar_config(self.cfg)
            o["pasta"], o["casos"] = pasta, casos
            o["var"].set(pasta)
            o["sub"].set(f"{len(casos)} caso(s): " + ", ".join(os.path.basename(c) for c in casos[:6])
                         + (" ..." if len(casos) > 6 else "") + "  |  aberto ao GERAR LOTES")
            self.log(f"{o['nome']}: {pasta} ({len(casos)} caso(s)) - sera aberta e extraida ao GERAR LOTES")
            if self.sessao_origem is o:      # trocou a pasta da origem cujo caso estava aberto
                self._trocar_para_origem1()
            self._atualizar_cabecalho_itens()

        def _validar_origem(self, pasta, o):
            """Casos IPED da pasta escolhida para a origem o, ou [] (com a mensagem ao usuario)."""
            try:
                casos = localizar_casos(pasta)
            except Exception as e:
                messagebox.showerror(o["nome"], str(e))
                return []
            if not casos:
                messagebox.showerror("Origem inválida",
                                     "Nenhum caso IPED encontrado nesta pasta (procurei por iped\\index).\n"
                                     "Selecione a pasta que contém o IPED-SearchApp.exe.")
                return []
            for oo in self.origens:
                if oo is not o and oo["pasta"] and os.path.normcase(oo["pasta"]) == os.path.normcase(pasta):
                    messagebox.showerror(o["nome"], f"Esta pasta já está na {oo['nome']}.")
                    return []
            if self.destino and any(self._dentro(self.destino, c) for c in casos):
                messagebox.showerror(o["nome"], "O DESTINO atual fica dentro desta pasta de caso. "
                                     "Escolha outro DESTINO ou outra origem.")
                return []
            if len(casos) > 1 and not messagebox.askyesno(
                    "Multicasos", f"Foram encontrados {len(casos)} casos IPED:\n\n" +
                    "\n".join(os.path.basename(c) for c in casos[:15]) +
                    ("\n..." if len(casos) > 15 else "") + "\n\nAbrir todos juntos (uma única extração)?"):
                return []
            return casos

        @staticmethod
        def _dentro(pasta, caso):
            pasta, caso = os.path.normcase(os.path.abspath(pasta)), os.path.normcase(os.path.abspath(caso))
            return pasta == caso or pasta.startswith(caso + os.sep)

        def _trocar_para_origem1(self):
            """Fecha o caso aberto (de outra origem) e reabre o da ORIGEM, para a contagem do quadro."""
            if self.sessao:
                self.sessao.fechar()
                self.sessao = None
            self.sessao_origem = None
            self.bt_gerar.habilitar(False)
            if self.origens[0]["pasta"]:
                self._abrir_sessao(self.origens[0])
            else:
                self._mostrar_contagem({})

        def _abrir_sessao(self, o):
            """Abre o caso da origem o (motor do IPED) e mostra a contagem no quadro."""
            if self.ocupado:          # aguarda a operacao em andamento terminar
                self.root.after(500, lambda: self._abrir_sessao(o))
                return
            pasta = o["pasta"]
            self.bt_gerar.habilitar(False)
            for l in list(self.lbl_qtd.values()) + [self.lbl_vazias]:
                l.config(text="…")
            self.barra.config(mode="indeterminate")
            self.barra.start(12)

            def run():
                try:
                    s = Sessao(pasta, self.cfg, self.log, self.status)
                    self.status(f"Abrindo o caso da {o['nome']} com o motor do IPED (pode levar alguns minutos)...")
                    try:
                        s.abrir()
                    except BaseException:
                        s.fechar()
                        raise
                    s.aplicar_vazias(so_se_mudou=True)   # opcao alterada enquanto o caso abria
                    self.sessao, self.sessao_origem = s, o
                    cont = s.contagem()
                    total = sum(cont.values())
                    self.log(f"Caso pronto: {total} itens candidatos com texto potencial.")
                    self.status(f"Caso aberto: {total} itens candidatos. Escolha o DESTINO e clique em GERAR LOTES.")

                    def ui():
                        self._mostrar_contagem(cont)
                        self._atualizar_cabecalho_itens()
                        self.bt_gerar.habilitar(True)
                    self.na_ui(ui)
                finally:
                    self.na_ui(lambda: (self.barra.stop(), self.barra.config(mode="determinate", value=0)))
            self.em_segundo_plano(run)

        # ------------------------------------------------------------ ORIGEM
        def escolher_origem(self):
            if self.ocupado:
                messagebox.showinfo("Aguarde", "Há uma operação em andamento.")
                return
            pasta = filedialog.askdirectory(title="ORIGEM - pasta do caso IPED (ou pasta com vários casos)",
                                            initialdir=self.cfg.get("ultima_origem", ""))
            if not pasta:
                return
            o = self.origens[0]
            casos = self._validar_origem(os.path.abspath(pasta), o)
            if not casos:
                return
            pasta = os.path.abspath(pasta)
            self.cfg["ultima_origem"] = os.path.dirname(pasta)
            salvar_config(self.cfg)
            if self.sessao:
                self.sessao.fechar()
                self.sessao = None
            self.sessao_origem = None
            o["pasta"], o["casos"] = pasta, casos
            self.lbl_origem.set(pasta)
            self.lbl_casos.set(f"{len(casos)} caso(s): " + ", ".join(os.path.basename(c) for c in casos[:6])
                               + (" ..." if len(casos) > 6 else ""))
            self._abrir_sessao(o)

        def _mostrar_contagem(self, cont):
            for g, l in self.lbl_qtd.items():
                l.config(text=f"{cont.get(g, 0):,}".replace(",", "."),
                         fg=COR_DESTAQUE if cont.get(g) else "#a08c5c")
            n = len(self.sessao.vazias_info) if self.sessao else 0
            self._atualizar_cabecalho_itens()
            self.lbl_vazias.config(text=f"{n:,}".replace(",", ".") if self.sessao else "–",
                                   fg=COR_DESTAQUE if n else "#a08c5c")

        def _mudou_vazias(self, *_):
            """Opcao "Descartar chats vazios": vale para a proxima geracao e atualiza a contagem."""
            sim = bool(self.var_vazias.get())
            if sim == bool(self.cfg.get("descartar_chats_vazios", True)):
                return
            if self.exportando or (self.ocupado and self.sessao):
                messagebox.showinfo("Aguarde", "Há uma operação em andamento. Altere esta opção depois "
                                    "que ela terminar.")
                self.var_vazias.set(not sim)
                return
            self.cfg["descartar_chats_vazios"] = sim
            salvar_config(self.cfg)
            if not self.sessao:      # caso ainda abrindo (ou nao escolhido): aplicada ao abrir
                return

            def run():
                self.sessao.aplicar_vazias()
                cont = self.sessao.contagem()
                self.na_ui(lambda: self._mostrar_contagem(cont))
                self.status(f"Contagem atualizada: {sum(cont.values())} itens candidatos.")
            self.em_segundo_plano(run)

        def _recontar(self):
            if not self.sessao:
                return

            def run():
                self.status("Recontando itens com o novo mínimo de OCR...")
                cont = self.sessao.contagem()
                self.na_ui(lambda: self._mostrar_contagem(cont))
                self.status(f"Contagem atualizada: {sum(cont.values())} itens candidatos.")
            self.em_segundo_plano(run)

        # ----------------------------------------------------------- DESTINO
        def escolher_destino(self):
            pasta = filedialog.askdirectory(title="DESTINO - pasta onde os lotes serão gravados",
                                            initialdir=self.destino or self.cfg.get("ultima_origem", ""))
            if not pasta:
                return
            pasta = os.path.abspath(pasta)
            if any(self._dentro(pasta, c) for o in self.origens for c in o["casos"]):
                messagebox.showerror("Destino", "O destino não pode ficar dentro da pasta de um caso.")
                return
            self.destino = pasta
            self.lbl_destino.set(pasta)
            self.cfg["ultimo_destino"] = pasta
            salvar_config(self.cfg)

        def abrir_destino(self):
            if self.destino and os.path.isdir(self.destino) and os.name == "nt":
                os.startfile(self.destino)

        # ------------------------------------------------------- GERAR LOTES
        def _grupos_on(self):
            return [g for g, v in self.var_grupo.items() if v.get()]

        def gerar(self, retomar=None):
            if self.exportando:
                if messagebox.askyesno("Cancelar", "Cancelar a geração em andamento?\n\n"
                                       "As origens já concluídas ficam preservadas e a extração pode ser "
                                       "retomada depois (Iniciar > Retomar extração interrompida)."):
                    self.cancelar.set()
                return
            if not self.sessao and not (self.origens[0]["pasta"] and not retomar):
                messagebox.showwarning("Origem", "Selecione a ORIGEM e aguarde o caso abrir.")
                return
            if not retomar and (any(o["pasta"] for o in self.origens[1:]) or
                                self.sessao_origem is not self.origens[0]):
                self._gerar_multi()
                return
            grupos = []
            if not retomar:
                if not self.destino:
                    self.escolher_destino()
                    if not self.destino:
                        return
                grupos = self._grupos_on()
                if not grupos:
                    messagebox.showwarning("Origens", "Marque ao menos uma origem de lote.")
                    return
                self.cfg["grupos"] = {g: v.get() for g, v in self.var_grupo.items()}
                salvar_config(self.cfg)
            self.cancelar.clear()
            self.exportando = True
            self.sessao.saida_atual = None
            self.bt_gerar.itemconfig(self.bt_gerar.rotulo, text="CANCELAR")

            def prog(n, tot, msg):
                self.na_ui(lambda: (self.barra.config(maximum=max(tot, 1), value=n),
                                    self.lbl_status.config(text=msg)))

            def run():
                try:
                    inicio = time.time()
                    saida, stats, arqs = self.sessao.exportar(self.destino, grupos, prog, self.cancelar.is_set,
                                                              retomar=retomar)
                    tempo = duracao(time.time() - inicio)
                    resumo = "\n".join(f"  {g}: {s['lotes']} lote(s), {s['incluidos']} itens"
                                       for g, s in sorted(stats.items(), key=lambda x: ORDEM_GRUPO.get(x[0], 99))
                                       if s["lotes"])
                    self.status(f"Concluído em {tempo}: {len(arqs)} lotes em {saida}")
                    self.na_ui(lambda: messagebox.showinfo(
                        f"Lotes gerados em {tempo}",
                        f"Carregue no Gemini Notebook os lotes .txt:\n{saida}\n\n"
                        f"{len(arqs)} lote(s):\n{resumo}"))
                except InterruptedError:
                    pasta = self.sessao.saida_atual
                    self.log("Geração cancelada. As origens concluídas foram preservadas.")
                    self.status("Geração cancelada - pode ser retomada em Iniciar > Retomar extração interrompida.")
                    if pasta:
                        self.na_ui(lambda: messagebox.showinfo(
                            "Geração cancelada",
                            f"As origens já concluídas foram preservadas em:\n{pasta}\n\n"
                            "Para continuar depois: Iniciar > Retomar extração interrompida."))
                except Exception as e:
                    pasta = self.sessao.saida_atual
                    msg = str(e)
                    self.log(f"ERRO: {msg}")
                    self.status("Extração interrompida por erro - veja o log.")

                    def perguntar():
                        if pasta and Sessao.ler_progresso(pasta):
                            if messagebox.askyesno(
                                    "Extração interrompida",
                                    f"{msg[:800]}\n\nAs origens já concluídas foram preservadas em:\n{pasta}\n\n"
                                    "Deseja retomar agora, a partir da origem em que parou?"):
                                self.root.after(800, lambda: self.gerar(retomar=pasta))
                        else:
                            messagebox.showerror("Erro", msg[:1500])
                    self.na_ui(perguntar)
                finally:
                    self.exportando = False
                    # a retomada usa a opcao de chats vazios gravada na extracao interrompida
                    self.na_ui(lambda: (self.bt_gerar.itemconfig(self.bt_gerar.rotulo, text="GERAR LOTES"),
                                        self.var_vazias.set(bool(self.cfg.get("descartar_chats_vazios", True)))))
            self.em_segundo_plano(run)

        def _gerar_multi(self):
            """MultiExtracao: as origens preenchidas, uma apos a outra, no mesmo DESTINO."""
            if not self.origens[0]["pasta"]:
                messagebox.showwarning("Origem", "Selecione a ORIGEM (a primeira) antes de gerar.")
                return
            if not self.destino:
                self.escolher_destino()
                if not self.destino:
                    return
            grupos = self._grupos_on()
            if not grupos:
                messagebox.showwarning("Origens", "Marque ao menos uma origem de lote.")
                return
            origens = [o for o in self.origens if o["pasta"]]
            if len(origens) > 1 and not messagebox.askyesno(
                    "MultiExtração",
                    f"Gerar os lotes de {len(origens)} origens, uma após a outra?\n\n" +
                    "\n".join(f"{o['nome']}: {o['pasta']}" for o in origens[:20]) +
                    ("\n..." if len(origens) > 20 else "") +
                    f"\n\nDestino: {self.destino}\nCada origem gera a sua pasta GeminiNotebook_<caminho do caso>_<data>. "
                    "As origens de lote marcadas no quadro valem para todas. Um caso é aberto por vez."):
                return
            self.cfg["grupos"] = {g: v.get() for g, v in self.var_grupo.items()}
            salvar_config(self.cfg)
            self.cancelar.clear()
            self.exportando = True
            self.bt_gerar.itemconfig(self.bt_gerar.rotulo, text="CANCELAR")

            def prog(n, tot, msg):
                self.na_ui(lambda: (self.barra.config(maximum=max(tot, 1), value=n),
                                    self.lbl_status.config(text=msg)))

            def ao_abrir(i, s):
                self.sessao, self.sessao_origem = s, origens[i]
                cont = s.contagem()
                self.na_ui(lambda: self._mostrar_contagem(cont))

            def run():
                try:
                    inicio = time.time()
                    res, s = multiextracao([(o["nome"], o["pasta"]) for o in origens], self.destino, grupos,
                                           self.cfg, self.log, self.status, prog, self.cancelar.is_set,
                                           sessao=self.sessao, ao_abrir=ao_abrir)
                    self.sessao = s
                    if s is None:
                        self.sessao_origem = None
                    tempo = duracao(time.time() - inicio)
                    ok = sum(1 for r in res if r["situacao"] == "concluida")
                    resumo = resumo_multiextracao(res)
                    self.log(f"MultiExtração: {ok} de {len(res)} origem(ns) concluída(s) em {tempo}\n{resumo}")
                    self.status(f"MultiExtração: {ok} de {len(res)} origem(ns) concluída(s) em {tempo} - {self.destino}")
                    titulo = f"MultiExtração - {ok} de {len(res)} concluída(s) em {tempo}"
                    texto = (f"Destino: {self.destino}\n\n{resumo[:3000]}\n\n"
                             "Carregue no Gemini Notebook os lotes .txt de cada pasta GeminiNotebook_...")
                    if any(r["situacao"].startswith(("cancelada", "ERRO")) and r["saida"] for r in res):
                        texto += ("\n\nUma origem interrompida pode ser retomada: selecione o mesmo caso na "
                                  "ORIGEM e use Iniciar > Retomar extração interrompida.")
                    self.na_ui(lambda: (messagebox.showinfo if ok == len(res) else messagebox.showwarning)(
                        titulo, texto))
                finally:
                    self.exportando = False

                    def ui():
                        self.bt_gerar.itemconfig(self.bt_gerar.rotulo, text="GERAR LOTES")
                        self.var_vazias.set(bool(self.cfg.get("descartar_chats_vazios", True)))
                        self._atualizar_cabecalho_itens()
                        if self.sessao is None:         # a ultima origem nao abriu: volta para a ORIGEM
                            self._trocar_para_origem1()
                    self.na_ui(ui)
            self.em_segundo_plano(run)

        def retomar_dialogo(self):
            if self.exportando or self.ocupado:
                messagebox.showinfo("Aguarde", "Há uma operação em andamento.")
                return
            if not self.sessao:
                messagebox.showwarning("Retomar", "Primeiro selecione na ORIGEM o mesmo caso da extração "
                                       "interrompida e aguarde ele abrir.")
                return
            pasta = filedialog.askdirectory(title="Selecione a pasta GeminiNotebook_... da extração interrompida",
                                            initialdir=self.destino or "")
            if not pasta:
                return
            estado = Sessao.ler_progresso(pasta)
            if not estado:
                messagebox.showerror("Retomar", f"Esta pasta não é uma extração do {NOME_APP} que possa ser "
                                     "retomada.\nSelecione a pasta GeminiNotebook_<caminho do caso>_<data>.")
                return
            if estado.get("situacao") == "concluida":
                messagebox.showinfo("Retomar", "Esta extração já foi concluída.")
                return
            feitos = ", ".join(estado.get("concluidos") or []) or "nenhuma"
            faltam = ", ".join(g for g in estado.get("grupos", []) if g not in (estado.get("concluidos") or []))
            if messagebox.askyesno("Retomar extração",
                                   f"Origens já concluídas: {feitos}\nA processar: {faltam}\n\nRetomar agora?"):
                self.gerar(retomar=pasta)

        # ------------------------------------------------------ configuracoes
        def _marcar_todos(self, sim):
            for v in self.var_grupo.values():
                v.set(sim)

        def _marcar_padrao(self):
            for cod, _, padrao in GRUPOS:
                self.var_grupo[cod].set(padrao)

        def _atualizar_filtro(self):
            partes = []
            if self.cfg.get("consulta"):
                partes.append(f"pesquisa: {self.cfg['consulta']}")
            if self.cfg.get("marcador"):
                partes.append(f"marcador: {self.cfg['marcador']}")
            self.lbl_filtro.config(text=("Filtros: " + "  |  ".join(partes)) if partes else "")
            if getattr(self, "_ajustar_quadro", None):
                self._ajustar_quadro()

        def configuracoes(self):
            d = tk.Toplevel(self.root)
            d.title("Configurações")
            d.configure(bg=COR_FUNDO)
            d.transient(self.root)
            d.grab_set()
            marcs = [""] + (self.sessao.marcadores if self.sessao else [])
            vs = {"pal": tk.StringVar(value=f"{limitar_palavras_lote(self.cfg.get('palavras_lote')):,}".replace(",", ".")),
                  "min": tk.StringVar(value=str(self.cfg["min_caracteres"])),
                  "ocr": tk.StringVar(value=str(self.cfg["min_ocr"])),
                  "fontes": tk.StringVar(value=str(self.cfg["limite_fontes"])),
                  "dedup": tk.BooleanVar(value=self.cfg["deduplicar"]),
                  "props": tk.BooleanVar(value=self.cfg["incluir_props"]),
                  "consulta": tk.StringVar(value=self.cfg.get("consulta", "")),
                  "marcador": tk.StringVar(value=self.cfg.get("marcador", "")),
                  "mem": tk.StringVar(value=self.cfg["memoria"]),
                  "iped": tk.StringVar(value=self.cfg.get("pasta_iped", ""))}
            frm = tk.Frame(d, bg=COR_FUNDO, padx=14, pady=12)
            frm.pack(fill="both", expand=True)

            def lbl(t, row):
                tk.Label(frm, text=t, bg=COR_FUNDO, fg=COR_TEXTO, font=("Segoe UI", 9)).grid(
                    row=row, column=0, sticky="w", pady=3)

            def sec(t, row):
                tk.Label(frm, text=t, bg=COR_FUNDO, fg=COR_TITULO, font=("Segoe UI", 10, "bold")).grid(
                    row=row, column=0, columnspan=3, sticky="w", pady=(8, 2))

            sec("Lotes", 0)
            lbl("Palavras por lote (de 100.000 a 500.000; padrão 200.000):", 1)
            ttk.Entry(frm, textvariable=vs["pal"], width=12).grid(row=1, column=1, sticky="w")
            lbl("Mín. caracteres por item:", 2)
            ttk.Entry(frm, textvariable=vs["min"], width=12).grid(row=2, column=1, sticky="w")
            lbl("Mín. caracteres de OCR (telefone, CPF, placa, R$ entram sempre):", 3)
            ttk.Entry(frm, textvariable=vs["ocr"], width=12).grid(row=3, column=1, sticky="w")
            lbl("Limite de fontes por notebook (aviso):", 4)
            ttk.Entry(frm, textvariable=vs["fontes"], width=12).grid(row=4, column=1, sticky="w")
            for k, (t, ch) in enumerate((("Remover itens com conteúdo idêntico (duplicados)", "dedup"),
                                         ("Incluir propriedades em itens estruturados (localizações, "
                                          "chamadas, contatos...)", "props")), 5):
                tk.Checkbutton(frm, text=t, variable=vs[ch], bg=COR_FUNDO, fg=COR_TEXTO,
                               selectcolor="white", activebackground=COR_FUNDO,
                               activeforeground=COR_TITULO).grid(row=k, column=0, columnspan=3, sticky="w")
            sec("Motor do IPED", 10)
            lbl("Memória Java (ex.: 4G, 8G):", 11)
            ttk.Entry(frm, textvariable=vs["mem"], width=12).grid(row=11, column=1, sticky="w")
            lbl("Pasta do IPED instalado (se o caso não trouxer lib/jre):", 12)
            ttk.Entry(frm, textvariable=vs["iped"], width=40).grid(row=12, column=1, sticky="w")
            ttk.Button(frm, text="...", width=3,
                       command=lambda: vs["iped"].set(filedialog.askdirectory(parent=d) or vs["iped"].get())
                       ).grid(row=12, column=2, sticky="w")

            def ok():
                try:
                    pal = int(vs["pal"].get().replace(".", "").replace(" ", ""))
                    novo = {"min_caracteres": int(vs["min"].get()),
                            "min_ocr": int(vs["ocr"].get()), "limite_fontes": int(vs["fontes"].get())}
                except ValueError:
                    messagebox.showerror("Erro", "Valores numéricos inválidos.", parent=d)
                    return
                if not PALAVRAS_LOTE_MIN <= pal <= PALAVRAS_LOTE_MAX:
                    messagebox.showerror("Erro", "Palavras por lote: informe de 100.000 a 500.000 "
                                         "(padrão 200.000).", parent=d)
                    return
                novo["palavras_lote"] = pal
                novo.update({"deduplicar": vs["dedup"].get(), "incluir_props": vs["props"].get(),
                             "consulta": "", "marcador": "",
                             "memoria": vs["mem"].get().strip() or "4G", "pasta_iped": vs["iped"].get().strip()})
                mudou_ocr = novo["min_ocr"] != self.cfg.get("min_ocr")
                self.cfg.update(novo)
                salvar_config(self.cfg)
                self._atualizar_filtro()
                d.destroy()
                if mudou_ocr and not self.exportando:
                    self._recontar()
            bt = tk.Frame(frm, bg=COR_FUNDO)
            bt.grid(row=13, column=0, columnspan=3, sticky="e", pady=(12, 0))
            ttk.Button(bt, text="Cancelar", command=d.destroy).pack(side="right", padx=4)
            ttk.Button(bt, text="Salvar", command=ok).pack(side="right")

        def ajuda(self):
            messagebox.showinfo("Como usar", (
                "1. ORIGEM: selecione a pasta do caso processado pelo IPED/IPEDIAR (a que contém o "
                "IPED-SearchApp.exe). Uma pasta com vários casos abre todos juntos (multicasos).\n\n"
                "2. Aguarde a contagem de itens por origem (chats, PDF, imagens com OCR...).\n\n"
                "3. DESTINO: pasta onde será criada a subpasta GeminiNotebook_<caminho do caso>_<data>, "
                "com o caminho completo da ORIGEM no nome (ex.: C:\\Casos\\Celular1\\IPED -> "
                "GeminiNotebook_C_Casos_Celular1_IPED_<data>).\n\n"
                "MultiExtração: o botão \"+ MultiExtração\" (abaixo de ORIGEM) acrescenta ORIGEM 2, "
                "ORIGEM 3... para outras indexações; o ✕ no canto remove a origem. GERAR LOTES processa todas, "
                "uma após a outra, no mesmo DESTINO: cada uma gera a sua pasta GeminiNotebook_<caminho do caso>_<data>. "
                "A contagem do quadro é a do caso aberto (indicado em \"itens\").\n\n"
                "4. Marque as origens desejadas e clique em GERAR LOTES. A opção \"Descartar chats "
                "vazios\" (marcada por padrão) deixa as conversas sem mensagens fora dos lotes, listadas "
                "em controle_da_extracao\\ITENS_DESCARTADOS.csv; desmarcada, elas entram no lote do "
                "aplicativo com o nome e os participantes.\n\n"
                "5. No Gemini Notebook, carregue os lotes .txt da pasta gerada. A subpasta "
                "controle_da_extracao (RELATORIO_EXTRACAO.txt, MANIFESTO_ITENS.csv e "
                "HASHES_SHA256_LOTES.txt) não deve ser carregada: fica para registro e conferência.\n\n"
                "Os lotes respeitam o limite do Gemini Notebook (500.000 palavras ou 200 MB por fonte): cada lote "
                "tem até o número de palavras escolhido em Configurações > Palavras por lote (padrão 200.000; "
                "de 100.000 a 500.000), contando também as separadas por pontuação, e no máximo 2,5 milhões "
                "de caracteres, para tabelas densas, sem espaços, também serem aceitas.\n\n"
                "Tudo roda nesta estação: o motor do IPED é aberto apenas em 127.0.0.1 e o caso é lido "
                "sem alterações."))

        def sobre(self):
            messagebox.showinfo("Sobre", f"{NOME_APP} v{VERSAO} - IPED ▸ Gemini Notebook\n"
                                "Contato, sugestões/melhorias: inv.elsilva@pc.pr.gov.br\n\n"
                                "Extrai o texto indexado pelo IPED (incluindo OCR de imagens e PDFs "
                                "digitalizados e transcrições de áudio) em lotes .txt por origem, "
                                "para uso no Gemini Notebook.\nExecução 100% local.")

        def _fechar(self):
            if self.exportando and not messagebox.askyesno("Sair", "Há uma geração em andamento. Sair mesmo assim?"):
                return
            self.cancelar.set()
            if self.sessao:
                self.sessao.fechar()
            self.root.destroy()

    root = tk.Tk()
    App(root)
    root.mainloop()


# ============================================================================
# Linha de comando
# ============================================================================

def main_cli(argv):
    ap = argparse.ArgumentParser(description=f"{NOME_APP} {VERSAO} - lotes .txt por origem para o Gemini Notebook")
    ap.add_argument("--origem", required=True, action="append",
                    help="pasta do caso IPED (ou pasta com varios casos); repita para MultiExtracao")
    ap.add_argument("--destino", default="", help="pasta onde sera criada a subpasta de lotes")
    ap.add_argument("--retomar", default=None, help="pasta GeminiNotebook_... de uma extracao interrompida")
    ap.add_argument("--grupos", default="", help="ex.: CHATS,PDF,IMAGENS_OCR (padrao: selecao padrao)")
    ap.add_argument("--max-palavras", type=int,
                    help="palavras por lote, de 100000 a 500000 (padrao 200000)")
    ap.add_argument("--min-ocr", type=int)
    ap.add_argument("--consulta", default=None)
    ap.add_argument("--marcador", default=None)
    ap.add_argument("--pasta-iped", default=None)
    ap.add_argument("--memoria", default=None)
    ap.add_argument("--incluir-chats-vazios", action="store_true",
                    help="inclui nos lotes as conversas sem mensagens (padrao: descartar)")
    a = ap.parse_args(argv)
    cfg = dict(PADRAO)
    cfg["descartar_chats_vazios"] = not a.incluir_chats_vazios
    for k, v in (("palavras_lote", a.max_palavras), ("min_ocr", a.min_ocr), ("consulta", a.consulta),
                 ("marcador", a.marcador), ("pasta_iped", a.pasta_iped), ("memoria", a.memoria)):
        if v is not None:
            cfg[k] = v
    grupos = [g.strip().upper() for g in a.grupos.split(",") if g.strip()] or \
        [g for g, _, on in GRUPOS if on]
    grupos = [x for g in grupos for x in ALIAS_GRUPOS.get(g, (g,))]
    def log(m):
        print(f"[{datetime.datetime.now():%H:%M:%S}] {m}", flush=True)
    if len(a.origem) > 1:     # MultiExtracao: uma pasta de lotes por origem, no mesmo destino
        if a.retomar or not a.destino:
            ap.error("MultiExtracao: informe --destino (a retomada e feita com uma --origem por vez)")
        ultimo_m = [0]

        def prog_m(n, tot, msg):
            if n == tot or time.time() - ultimo_m[0] > 5:
                ultimo_m[0] = time.time()
                log(msg)
        res, s = multiextracao([(f"ORIGEM {i}" if i > 1 else "ORIGEM", o) for i, o in enumerate(a.origem, 1)],
                               a.destino, grupos, cfg, log, progresso=prog_m)
        if s:
            s.fechar()
        print(resumo_multiextracao(res))
        return 0 if all(r["situacao"] == "concluida" for r in res) else 1
    s = Sessao(a.origem[0], cfg, log)
    try:
        s.abrir()
        for g, n in sorted(s.contagem().items(), key=lambda x: ORDEM_GRUPO.get(x[0], 99)):
            log(f"  {g:<19} {n:>8} itens candidatos")
        ultimo = [0]

        def prog(n, tot, msg):
            if n == tot or time.time() - ultimo[0] > 5:
                ultimo[0] = time.time()
                log(msg)
        if not a.retomar and not a.destino:
            ap.error("informe --destino (ou --retomar <pasta da extracao interrompida>)")
        saida, _, arqs = s.exportar(a.destino, grupos, prog, retomar=a.retomar)
        print(open(os.path.join(saida, PASTA_CONTROLE, "RELATORIO_EXTRACAO.txt"), encoding="utf-8").read())
    finally:
        s.fechar()
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(main_cli(sys.argv[1:]))
    iniciar_gui()
