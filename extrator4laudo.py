#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Extrator4Laudo (laudo PDF -> Gemini Notebook)

Le diretamente os PDFs do laudo e dos anexos de extracao de celular (PCPR / MobileMerger), SEM IPED,
e gera lotes .txt numerados por ORIGEM, no mesmo formato do Extrator4Iped:
  CHATS_INDIVIDUAIS_WHATSAPP_001.txt, CHATS_GRUPOS_FACEBOOK_MESSENGER_001.txt, CHATS_INDIVIDUAIS_SMS_001.txt,
  EMAILS_001.txt, CONTATOS_001.txt, CHAMADAS_001.txt, LOCALIZACOES_001.txt, NAVEGACAO_001.txt,
  AGENDA_NOTAS_001.txt, EVENTOS_001.txt, FINANCEIRO_001.txt, APARELHO_001.txt, ARQUIVOS_001.txt,
  LINHA_DO_TEMPO_001.txt, OUTROS_001.txt, LAUDO_001.txt

Como le o anexo: cada pagina tem tabelas desenhadas (linhas vetoriais). O programa le as linhas e
colunas desenhadas, junta o texto de cada celula e reconhece cada tabela pelo titulo impresso nela
("Tabela 12: Chamadas", "Tabela 30: WhatsApp (5541...)") e pelo cabecalho das colunas - o sumario
(marcadores) do PDF as vezes vem incompleto ou fora de ordem e nao e usado para classificar.
Anexos em varios volumes (_1, _2...) sao lidos em sequencia, como um unico aparelho.

Sem internet. Os PDFs sao abertos somente para leitura.

Uso:
  interface grafica:  Extrator4Laudo.exe (Windows) ou ./Extrator4Laudo (Linux)   (ou python extrator4laudo.py)
  linha de comando:   python extrator4laudo.py --origem <pasta ou PDF> --destino <pasta>
                      (o executavel aceita os mesmos parametros)
                      [--grupos CHATS,CHAMADAS,...] [--listar]
"""

import argparse
import csv
import datetime
import getpass
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata

import iped2notebook as base
from iped2notebook import (LIMITE_PALAVRAS_GEMINI, LOTE_MAX_CARACTERES, PALAVRAS_LOTE_MAX, PALAVRAS_LOTE_MIN,
                           PALAVRAS_LOTE_PADRAO, PASTA_CONTROLE, limitar_palavras_lote,
                           GRUPOS_CHAT, ALIAS_GRUPOS, SemItensParaExportar, agora, arq_exemplo,
                           cabecalho_conversa, caminho_recurso, carregar_config, duracao,
                           gravar_kml, grupo_base, limpar_texto, resumo_multiextracao, rotulos_distintos,
                           salvar_config, sha256_arquivo, sha256_texto, subgrupo_chat,
                           COR_BOTAO, COR_BOTAO_HOVER, COR_DESTAQUE, COR_FUNDO, COR_LOG, COR_SUAVE, COR_TEXTO,
                           COR_TITULO)

VERSAO = "1.2"
NOME_APP = "Extrator4Laudo"
# as rotinas reaproveitadas do Extrator4Iped (configuracao em %APPDATA%, cabecalhos) usam estes nomes
base.NOME_APP, base.VERSAO = NOME_APP, VERSAO


def _pasta_config_unix():
    """Linux: configuracao em ~/.config/Extrator4Laudo (no Windows segue %APPDATA%, pela rotina do base)."""
    p = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"),
                     NOME_APP)
    os.makedirs(p, exist_ok=True)
    return p


if os.name != "nt":
    base.pasta_config = _pasta_config_unix
    # o executavel Linux leva o fontconfig com que foi compilado, que procura a configuracao na pasta
    # de compilacao: aponta para a do sistema (arquivo e pasta conf.d), para a janela achar as fontes
    if getattr(sys, "frozen", False) and not os.environ.get("FONTCONFIG_FILE"):
        _pasta_fc = (os.environ.get("FONTCONFIG_PATH") or "/etc/fonts").split(":")[0] or "/etc/fonts"
        if os.path.isfile(os.path.join(_pasta_fc, "fonts.conf")):
            os.environ["FONTCONFIG_FILE"] = os.path.join(_pasta_fc, "fonts.conf")
            os.environ.setdefault("FONTCONFIG_PATH", _pasta_fc)

PADRAO = {"palavras_lote": PALAVRAS_LOTE_PADRAO, "max_palavras": PALAVRAS_LOTE_PADRAO, "min_caracteres": 20, "deduplicar": True, "limite_fontes": 300,
          "descartar_chats_vazios": True, "registros_por_item": 200}

# ============================================================================
# Grupos de lote (origens)
# ============================================================================

GRUPOS = [
    # codigo,            rotulo,                                        marcado por padrao
    ("CHATS_GRUPOS",      "Chats em grupo (WhatsApp, Messenger...)",     True),
    ("CHATS_INDIVIDUAIS", "Chats individuais, SMS e MMS",                True),
    ("CHATS_STATUS",      "Status do WhatsApp (publicações)",            True),
    ("EMAILS",            "E-mails",                                     True),
    ("CONTATOS",          "Contatos e contas de usuário",                True),
    ("CHAMADAS",          "Chamadas",                                    True),
    ("LOCALIZACOES",      "Localizações, ERBs e redes Wi-Fi",            True),
    ("NAVEGACAO",         "Navegação e buscas na internet",              True),
    ("AGENDA_NOTAS",      "Calendário e anotações",                      True),
    ("EVENTOS",           "Aplicativos e log de eventos",                True),
    ("FINANCEIRO",        "Transações financeiras e cartões",            True),
    ("APARELHO",          "Aparelho, chip (SIM) e fontes de dados",      True),
    ("ARQUIVOS",          "Arquivos listados (nome, caminho, datas)",    True),
    ("OUTROS",            "Outras tabelas do anexo",                     True),
    ("LAUDO",             "Texto do laudo e de outros PDFs",             True),
    ("LINHA_DO_TEMPO",    "Linha do tempo do anexo (repete o resto)",    False),
]
ROTULO_GRUPO = base._PorGrupo({g[0]: g[1] for g in GRUPOS}, "rotulo")
ORDEM_GRUPO = base._PorGrupo({g[0]: i for i, g in enumerate(GRUPOS)}, "ordem")
base.ROTULO_GRUPO, base.ORDEM_GRUPO = ROTULO_GRUPO, ORDEM_GRUPO

# aplicativos de e-mail: conversas com "Detalhes da Conversacao" destes apps vao para EMAILS
_APPS_EMAIL = ("gmail", "outlook", "e-mail", "email", "mail", "yahoo", "hotmail", "proton")

# ============================================================================
# Leitura das tabelas desenhadas de uma pagina
# ============================================================================

_RE_INVISIVEIS = base._RE_INVISIVEIS
_RE_ESPACOS = base._RE_ESPACOS_ESPECIAIS


def _limpa(t):
    return _RE_ESPACOS.sub(" ", _RE_INVISIVEIS.sub("", (t or "").replace("\x00", "")))


def _uniq(vals, tol=1.2):
    out = []
    for v in sorted(vals):
        if not out or v - out[-1] > tol:
            out.append(v)
    return out


def _grade(page):
    """Linhas horizontais e verticais (tracos ou retangulos finos) e retangulos preenchidos."""
    hs, vs = [], []
    for x in page.get_drawings():
        for it in x["items"]:
            if it[0] == "l":
                a, b = it[1], it[2]
                if abs(a.y - b.y) < 0.6 and abs(b.x - a.x) > 15:
                    hs.append(a.y)
                elif abs(a.x - b.x) < 0.6 and abs(b.y - a.y) > 2:
                    vs.append((a.x, min(a.y, b.y), max(a.y, b.y)))
            elif it[0] == "re":
                r = it[1]
                if r.height < 1.6 and r.width > 15:
                    hs.append((r.y0 + r.y1) / 2)
                elif r.width < 1.6 and r.height > 2:
                    vs.append(((r.x0 + r.x1) / 2, r.y0, r.y1))
    return hs, vs


def _juntar(spans, com_y=False):
    """Spans [(bbox, texto)] -> texto com uma linha por linha de base."""
    spans = sorted(spans, key=lambda s: (round((s[0][1] + s[0][3]) / 2), s[0][0]))
    rows = []
    for bb, t in spans:
        cy = (bb[1] + bb[3]) / 2
        if rows and abs(rows[-1][0] - cy) < 2.5:
            rows[-1][1].append((bb, t))
        else:
            rows.append([cy, [(bb, t)]])
    res = []
    for cy, ss in rows:
        ss.sort(key=lambda s: s[0][0])
        txt = ""
        for i, (bb, t) in enumerate(ss):
            if i and bb[0] - ss[i - 1][0][2] > 1.5 and not txt.endswith(" ") and not t.startswith(" "):
                txt += " "
            txt += t
        txt = re.sub(r"[ \t]+", " ", txt).strip()
        if txt:
            res.append((cy, txt) if com_y else txt)
    return res if com_y else "\n".join(res)


def tabela_pagina(page):
    """-> (bandas, soltas). bandas: [{'y0','y1','cells':[texto...]}] (uma banda = uma linha da tabela);
    soltas: [(y, texto)] fora das tabelas (cabecalho/rodape da pagina, paragrafos)."""
    import pymupdf
    hs, vs = _grade(page)
    ys = _uniq(hs)
    bandas = []
    for y0, y1 in zip(ys, ys[1:]):
        if y1 - y0 < 3:
            continue
        cy = (y0 + y1) / 2
        xs = _uniq([v[0] for v in vs if v[1] <= cy <= v[2]])
        if len(xs) < 2:
            continue
        cols = [(a, b) for a, b in zip(xs, xs[1:]) if b - a > 2]
        bandas.append({"y0": y0, "y1": y1, "cols": cols, "spans": [[] for _ in cols]})
    soltas = []
    flags = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP
    for b in page.get_text("dict", flags=flags)["blocks"]:
        for l in b.get("lines", []):
            for s in l["spans"]:
                t = _limpa(s["text"])
                if not t.strip():
                    continue
                bb = s["bbox"]
                cx, cy = (bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2
                alvo = None
                for bd in bandas:
                    if bd["y0"] <= cy <= bd["y1"]:
                        for k, (a, b2) in enumerate(bd["cols"]):
                            if a - 1 <= cx <= b2 + 1:
                                alvo = bd["spans"][k]
                                break
                        break
                (soltas if alvo is None else alvo).append((bb, t))
    for bd in bandas:
        bd["cells"] = [_juntar(sp) for sp in bd.pop("spans")]
    return bandas, _juntar(soltas, com_y=True)


# ============================================================================
# Localizar laudos e anexos na ORIGEM
# ============================================================================

_PASTAS_IGNORADAS = {"files", "sqlite", "json", "locations", "sources", "$recycle.bin",
                     "system volume information", PASTA_CONTROLE}
_PDFS_IGNORADOS = {"fera.pdf"}
_RE_VOLUME = re.compile(r"(?i)^(.*?)_(\d{1,3})\.pdf$")
_RE_PARTE = re.compile(r"(?i)^(.*?)_parte_?(\d+)[^\\/]*\.pdf$")
_RE_SECAO_ANEXO = re.compile(r"(?i)^\d+(\.\d+)*\.?\s+(informa[çc][õo]es gerais|redes sociais|fontes de dados|"
                             r"linha do tempo|contatos|chamadas)\b")


def eh_anexo_pdf(caminho):
    """PDF de anexo de extracao (PCPR/MobileMerger): sumario com as secoes tipicas ou paginas com
    "Anexo ao Laudo" e tabelas "Tabela N:"."""
    import pymupdf
    try:
        doc = pymupdf.open(caminho)
    except Exception:
        return False
    try:
        if any(_RE_SECAO_ANEXO.match((t or "").strip()) for _, t, _ in doc.get_toc()[:400]):
            return True
        txt = "".join(doc[i].get_text() for i in range(min(doc.page_count, 4)))
        return bool(re.search(r"(?i)anexo ao laudo", txt) and re.search(r"Tabela \d+:", txt))
    except Exception:
        return False
    finally:
        doc.close()


def localizar_laudos(origem, profundidade=7, status=lambda m: None):
    """{'aparelhos': [{'nome', 'chave', 'volumes': [pdfs]}], 'pdfs': [outros PDFs]}.
    Volumes do mesmo anexo (_1, _2... ou _parte1, _parte2...) formam um aparelho. Copias divididas
    (pastas *_PARTES_*, arquivos *_parteN quando o original esta presente) sao ignoradas."""
    origem = os.path.abspath(origem)
    if os.path.isfile(origem):
        if not origem.lower().endswith(".pdf"):
            return {"aparelhos": [], "pdfs": []}
        pasta = os.path.dirname(origem)
        m = _RE_VOLUME.match(os.path.basename(origem))
        candidatos = [origem]
        if m:       # um volume escolhido: os demais volumes do mesmo anexo entram junto
            for n in os.listdir(pasta):
                mm = _RE_VOLUME.match(n)
                if mm and mm.group(1).casefold() == m.group(1).casefold() and n.casefold() != \
                        os.path.basename(origem).casefold():
                    candidatos.append(os.path.join(pasta, n))
    else:
        candidatos = []
        raiz_n = origem.rstrip("\\/").count(os.sep)
        for raiz, dirs, arqs in os.walk(origem):
            # pastas de caso do IPED (indice, exportados), da ferramenta e copias divididas ficam de fora
            dirs[:] = sorted(d for d in dirs if d.casefold() not in _PASTAS_IGNORADAS
                             and "_partes" not in d.casefold()
                             and raiz.rstrip("\\/").count(os.sep) - raiz_n < profundidade
                             and not base.eh_caso(os.path.join(raiz, d)))
            for a in sorted(arqs):
                # FERA.pdf: manual do visualizador FERA que acompanha os anexos (nao e conteudo do caso)
                if a.lower().endswith(".pdf") and a.casefold() not in _PDFS_IGNORADOS:
                    candidatos.append(os.path.join(raiz, a))
    anexos, pdfs = [], []
    for i, c in enumerate(candidatos, 1):
        status(f"Verificando PDFs da ORIGEM: {i}/{len(candidatos)} - {os.path.basename(c)}")
        (anexos if eh_anexo_pdf(c) else pdfs).append(c)
    # agrupa volumes
    grupos = {}
    nomes = {os.path.basename(a).casefold() for a in anexos}
    for a in anexos:
        pasta, n = os.path.split(a)
        mp, mv = _RE_PARTE.match(n), _RE_VOLUME.match(n)
        if mp:
            pref = mp.group(1)
            # parte de um PDF dividido cujo original tambem esta na ORIGEM: ignorada
            if any(x.startswith(pref.casefold()) and "_parte" not in x for x in nomes):
                continue
            chave, num = (pasta.casefold(), pref.casefold()), int(mp.group(2))
            nome = pref
        elif mv:
            chave, num, nome = (pasta.casefold(), mv.group(1).casefold()), int(mv.group(2)), mv.group(1)
        else:
            chave, num, nome = (pasta.casefold(), n[:-4].casefold()), 0, n[:-4]
        g = grupos.setdefault(chave, {"nome": nome, "chave": os.path.join(pasta, nome), "volumes": []})
        g["volumes"].append((num, a))
    aparelhos = []
    for g in grupos.values():
        g["volumes"] = [a for _, a in sorted(g["volumes"])]
        aparelhos.append(g)
    aparelhos.sort(key=lambda g: g["chave"].casefold())
    # nomes repetidos (mesmo anexo em pastas diferentes): acrescenta a pasta
    vistos = {}
    for g in aparelhos:
        vistos.setdefault(g["nome"].casefold(), []).append(g)
    for lst in vistos.values():
        if len(lst) > 1:
            for g in lst:
                g["nome"] = f"{os.path.basename(os.path.dirname(g['chave']))}_{g['nome']}"
    return {"aparelhos": aparelhos, "pdfs": sorted(pdfs, key=str.casefold)}


# ============================================================================
# Leitor de um anexo (todos os volumes em sequencia)
# ============================================================================

_RE_TITULO_TAB = re.compile(r"^Tabela\s+(\d+)\s*[:.]\s*(.*)$", re.I | re.S)
_RE_ITEM_N = re.compile(r"^(\d+)\.$")
_RE_FLS = re.compile(r"^Fls\.?\s*(\d+)\b", re.I)
_RE_LINHA_TEMPO = re.compile(r"(?i)^(\d+\.?\s+)?linha do tempo\b")
_RE_DATA_LINHA = re.compile(r"^\d{2}/\d{2}/\d{4}$")


def _linha1(t):
    return re.sub(r"\s+", " ", t or "").strip()


def _titulo_limpo(t):
    """Tira '(continuação)' e a parte '[k/n]' (tabela dividida entre volumes: a parte 2 continua a 1)."""
    t = re.sub(r"(?i)\s*\((continua[çc][ãa]o|cont\.)\)\s*$", "", _linha1(t))
    t = re.sub(r"\s*\[\d+/\d+\]\s*$", "", t)
    return t.strip()


def _norm(t):
    t = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode().casefold()
    return re.sub(r"\s*/\s*", "/", re.sub(r"\s+", " ", t)).strip()


def _faixas_linha_tempo(doc):
    """Paginas (0-based) da secao Linha do Tempo segundo o sumario: {(ini, fim)}."""
    try:
        toc = doc.get_toc(simple=False)
    except Exception:
        return []
    proprio = os.path.basename(doc.name).casefold()
    ents = []
    for nivel, tit, pg, dest in toc:
        p = pg - 1 if isinstance(pg, int) and pg > 0 else None
        if p is None and isinstance(dest, dict):
            arq, _, frag = (dest.get("file") or "").partition("#")
            nome = frag.split("nameddest=", 1)[1] if "nameddest=" in frag else dest.get("nameddest")
            if nome and (not arq or os.path.basename(arq).casefold() == proprio):
                try:
                    r = doc.resolve_link("#nameddest=" + nome)
                    if r and r[0] is not None:
                        p = r[0] if isinstance(r[0], int) else r[0][1]
                except Exception:
                    p = None
        ents.append((nivel, (tit or "").strip(), p if isinstance(p, int) and p >= 0 else None))
    faixas = []
    for i, (nivel, tit, p) in enumerate(ents):
        if nivel == 1 and p is not None and _RE_LINHA_TEMPO.match(tit):
            prox = next((e[2] for e in ents[i + 1:] if e[0] == 1 and e[2] is not None), None)
            # comeca na pagina seguinte ao titulo (a do titulo pode trazer o fim da secao anterior)
            faixas.append((p + 1, (prox - 1) if prox is not None else doc.page_count - 1))
    return faixas


def _paginas(caminho, indices, reabrir=400):
    """(indice, pagina) dos indices pedidos. O MuPDF guarda na memoria os objetos de cada pagina lida
    ate fechar o documento (~170 KB/pagina nos anexos); reabrir a cada 400 paginas mantem a memoria baixa
    em anexos de dezenas de milhares de paginas."""
    import pymupdf
    doc = pymupdf.open(caminho)
    try:
        for k, i in enumerate(indices):
            if k and k % reabrir == 0:
                doc.close()
                doc = pymupdf.open(caminho)
            yield i, doc[i]
    finally:
        doc.close()


class LeitorAnexo:
    """Le as tabelas de um anexo (volumes em sequencia). Resultado: self.tabelas =
    [{'num', 'titulo', 'cab', 'linhas': [(cells, pag 1-based, fls, volume 0-based)]}]."""

    def __init__(self, nome, volumes, status=lambda m: None, cancelado=lambda: False):
        self.nome, self.volumes = nome, volumes
        self.status, self.cancelado = status, cancelado
        self.tabelas = []
        self.paginas = []           # paginas de cada volume
        self.faixas_lt = []         # [(volume, ini, fim)] paginas da linha do tempo (sumario)
        self.linhas_lt_estimadas = 0
        self.sem_tabela = 0         # linhas de tabela sem titulo reconhecido (ignoradas)

    def _faixas(self):
        import pymupdf
        for vi, v in enumerate(self.volumes):
            with pymupdf.open(v) as d:
                self.paginas.append(d.page_count)
                for a, b in _faixas_linha_tempo(d):
                    self.faixas_lt.append((vi, a, b))

    def estimar_linha_tempo(self):
        """Conta (rapido, pelo texto) os registros da linha do tempo: uma data dd/mm/aaaa sozinha na linha."""
        n_pag = sum(b - a + 1 for _, a, b in self.faixas_lt)
        passo = max(1, n_pag // 300)            # amostra de ~300 paginas, extrapolada para o total
        lidas = achados = 0
        for vi, a, b in self.faixas_lt:
            for p, pagina in _paginas(self.volumes[vi], range(a, b + 1, passo)):
                lidas += 1
                if lidas % 50 == 0:
                    if self.cancelado():
                        raise InterruptedError("Leitura cancelada.")
                    self.status(f"Estimando a linha do tempo de {self.nome}: pagina {p + 1}")
                achados += sum(1 for l in pagina.get_text().splitlines() if _RE_DATA_LINHA.match(l.strip()))
        total = round(achados * n_pag / lidas) if lidas else 0
        self.linhas_lt_estimadas = total
        return total

    def ler(self, linha_tempo=False, so_linha_tempo=False):
        """Le as tabelas. linha_tempo=False pula as paginas da Linha do Tempo (pelo sumario);
        so_linha_tempo=True le somente essas paginas."""
        import pymupdf
        pymupdf.TOOLS.mupdf_display_errors(False)
        if not self.paginas:
            self._faixas()
        if so_linha_tempo:
            linha_tempo = True
        self.tabelas = []
        tab, esperando_cab = None, False
        mapas = []                          # por volume: quais paginas serao lidas
        for vi in range(len(self.volumes)):
            lt = [(a, b) for v, a, b in self.faixas_lt if v == vi]
            mapa = []
            for pg in range(self.paginas[vi]):
                em_lt = any(a <= pg <= b for a, b in lt)
                mapa.append(not ((em_lt and not linha_tempo) or (so_linha_tempo and not em_lt)))
            mapas.append(mapa)
        total = sum(sum(m) for m in mapas)
        feitas = 0
        for vi, vol in enumerate(self.volumes):
            npag = self.paginas[vi]
            ler_pg = mapas[vi]
            novo_volume = True
            ultimo = -1                     # ultima pagina lida neste volume
            for pg, page in _paginas(vol, [i for i in range(npag) if ler_pg[i]]):
                feitas += 1
                if feitas % 50 == 0:
                    if self.cancelado():
                        raise InterruptedError("Leitura cancelada.")
                    self.status(f"Lendo {self.nome}" + (f" (volume {vi + 1}/{len(self.volumes)})"
                                                        if len(self.volumes) > 1 else "")
                                + f": pagina {pg + 1}/{npag} ({feitas * 100 // max(total, 1)}%)")
                # voltou de um trecho pulado: a tabela anterior terminou (pular so a capa do volume nao conta)
                if pg - ultimo > 1 and not (ultimo == -1 and pg == 1):
                    tab, esperando_cab = None, False
                ultimo = pg
                bandas, soltas = tabela_pagina(page)
                fls = None
                for y, t in soltas:
                    m = _RE_FLS.match(t)
                    if m and y < 160:
                        fls = int(m.group(1))
                        break
                for bd in bandas:
                    cells = bd["cells"]
                    c0 = _linha1(cells[0])
                    if len(cells) == 1 or not any(c.strip() for c in cells[1:]):
                        m = _RE_TITULO_TAB.match(c0)
                        if m:
                            num, tit = int(m.group(1)), _titulo_limpo(m.group(2))
                            continua = tab is not None and _norm(tab["titulo"]) == _norm(tit) and (
                                tab["num"] == num or novo_volume)
                            if not continua:
                                tab = {"num": num, "titulo": tit, "cab": None, "linhas": [], "volume": vi,
                                       "pag": pg + 1}
                                self.tabelas.append(tab)
                            esperando_cab = True
                            novo_volume = False
                            continue
                    if tab is None:
                        self.sem_tabela += 1
                        continue
                    lin = [_linha1(c) for c in cells]
                    if esperando_cab:
                        esperando_cab = False
                        if not _RE_ITEM_N.match(lin[0]) and not re.match(r"^\d{2}/\d{2}/\d{4}", lin[0]):
                            if tab["cab"] is None:
                                tab["cab"] = lin
                            continue
                    if tab["cab"] and lin == tab["cab"]:
                        continue
                    if not any(lin):
                        continue
                    tab["linhas"].append((cells, pg + 1, fls, vi))
                novo_volume = False
        return self.tabelas


# ============================================================================
# Classificacao das tabelas e formatacao dos registros
# ============================================================================

_REGRAS_TITULO = [
    # (prefixo do titulo normalizado, grupo)
    ("informacoes gerais", "APARELHO"), ("fontes de dados", "APARELHO"), ("msisdn", "APARELHO"),
    ("sdn", "APARELHO"), ("ecc", "APARELHO"), ("imsi", "APARELHO"), ("iccid", "APARELHO"),
    ("resumo", "APARELHO"), ("aparelho", "APARELHO"),
    ("contas de usuario", "CONTATOS"), ("contatos", "CONTATOS"), ("contas", "CONTATOS"),
    ("chamadas", "CHAMADAS"), ("ligacoes", "CHAMADAS"),
    ("historico de navegacao", "NAVEGACAO"), ("buscas realizadas", "NAVEGACAO"), ("favoritos", "NAVEGACAO"),
    ("downloads", "NAVEGACAO"), ("cookies", "NAVEGACAO"), ("navegacao", "NAVEGACAO"),
    ("calendario", "AGENDA_NOTAS"), ("anotacoes", "AGENDA_NOTAS"), ("notas", "AGENDA_NOTAS"),
    ("torres de celular", "LOCALIZACOES"), ("redes sem fio", "LOCALIZACOES"), ("localizacoes", "LOCALIZACOES"),
    ("aplicativos", "EVENTOS"), ("log de eventos", "EVENTOS"), ("eventos", "EVENTOS"),
    ("knowledgec", "EVENTOS"), ("biome", "EVENTOS"), ("notificacoes", "EVENTOS"),
    ("transacoes financeiras", "FINANCEIRO"), ("cartoes de credito", "FINANCEIRO"), ("carteira", "FINANCEIRO"),
    ("wallet", "FINANCEIRO"), ("financ", "FINANCEIRO"),
    ("linha do tempo", "LINHA_DO_TEMPO"),
]


def _titulo_base(t):
    """'Contatos - Cartão SIM 1' -> 'contatos'; 'Linha do Tempo [1/2]' -> 'linha do tempo'."""
    t = _norm(t)
    t = re.sub(r"\s*\[\d+/\d+\]\s*$", "", t)
    t = re.sub(r"\s+-\s+(cartao sim|cartao de memoria|sim)\b.*$", "", t)
    return t.strip()


def classificar(tab):
    """-> (grupo, tipo). tipo: conversa | sms | mms | email | registro."""
    tit = _titulo_base(tab["titulo"])
    cab = [_norm(h) for h in tab["cab"] or []]
    if any(h.startswith("detalhes da conversa") for h in cab):
        app = tit.split("(")[0].strip()
        if any(a in app for a in _APPS_EMAIL) or tit.startswith("correio eletronico"):
            return "EMAILS", "conversa"
        return "CHATS", "conversa"
    if tit.startswith("mensagens de texto") or tit in ("sms", "mensagens sms"):
        return "CHATS", "sms"
    if tit.startswith("mensagens multimidia") or tit in ("mms", "mensagens mms"):
        return "CHATS", "mms"
    if tit in ("email", "e-mail", "emails", "e-mails") or tit.startswith("correio eletronico"):
        return ("EMAILS", "email") if any("mensagem" in h for h in cab) else ("APARELHO", "registro")
    if any(h.startswith("informacoes miniatura") or h.startswith("informacoes metadados") for h in cab):
        return "ARQUIVOS", "registro"
    if cab[:2] == ["tipo de arquivo", "alerta"] or (cab[:2] and cab[0] == "aplicativo" and
                                                    cab[1].startswith("conta")):
        return "APARELHO", "registro"          # resumos (arquivos por tipo, contas por aplicativo)
    if tit in ("redes sociais", "arquivos", "correio eletronico (email)"):
        return "APARELHO", "registro"
    if tit == "localizacao":                    # localizacao do chip (Parametro/Valor)
        return "APARELHO", "registro"
    for pref, g in _REGRAS_TITULO:
        if tit.startswith(pref):
            return g, "registro"
    return "OUTROS", "registro"


_RE_ROTULO = re.compile(r"^[A-ZÀ-ÚÇ][\wÀ-ÿ /().*#-]{0,45}:(\s|$)")
_VAZIOS = {"(#n/d)", "—", "-", "", "(#n/a)", "n/d"}


def _eh_vazio(fr):
    m = _RE_ROTULO.match(fr)
    v = fr[m.end():] if m else fr
    return v.strip().casefold() in _VAZIOS


def campos_celula(t):
    """Texto de uma celula -> fragmentos 'Rotulo: valor' (linhas quebradas reunidas; vazios fora)."""
    out = []
    for l in (x.strip() for x in (t or "").split("\n")):
        if not l:
            continue
        if out and not _RE_ROTULO.match(l):
            prev = out[-1]
            # URL/hash/nome de arquivo quebrado no fim da linha: junta sem espaco
            sep = "" if (re.search(r"\S{22,}$", prev) and " " not in l) else " "
            out[-1] = prev + sep + l
        else:
            out.append(l)
    return [x for x in out if not _eh_vazio(x)]


_RE_DATA = re.compile(r"(\d{2})/(\d{2})/(\d{4})(?:\s+(\d{2}:\d{2}(?::\d{2})?))?")


def _chave_data(txt):
    m = _RE_DATA.search(txt or "")
    if not m:
        return None, None
    d, mo, a, h = m.groups()
    return f"{a}-{mo}-{d} {h or '00:00:00'}", f"{d}/{mo}/{a}"


def _eh_col_data(h):
    return h in ("data/hora", "data", "criacao", "data de criacao", "data e hora", "horario", "inicio",
                 "data/hora (utc)", "data/hora inicial") or h.startswith("data/hora")


def _num_item(t):
    m = re.match(r"^\s*(\d+)\.?\s*$", t or "")
    return int(m.group(1)) if m else None


_RE_COORD = re.compile(r"\((-?\d{1,2}\.\d{3,})\s*,\s*(-?\d{1,3}\.\d{3,})\)")


def _unir_continuacoes(linhas):
    """Linha com a 1a celula vazia continua o registro anterior (registro quebrado entre paginas)."""
    regs = []
    for cells, pag, fls, vol in linhas:
        if not cells[0].strip() and regs and len(cells) == len(regs[-1]["cells"]):
            r = regs[-1]
            r["cells"] = [(a + "\n" + b).strip("\n") if b.strip() else a for a, b in zip(r["cells"], cells)]
            r["pag_fim"], r["fls_fim"], r["vol_fim"] = pag, fls or r["fls_fim"], vol
            continue
        if not cells[0].strip() and not regs:
            continue        # sub-cabecalho
        regs.append({"cells": list(cells), "pag": pag, "pag_fim": pag, "fls": fls, "fls_fim": fls,
                     "vol": vol, "vol_fim": vol})
    return regs


def referencia(r, n_vol, item=None):
    """'item 12, fls. 345' / 'item 12, fls. 345-346'. Anexo em volumes (as fls. recomecam em 1 a cada
    volume): 'item 12, vol. 2, fls. 40' / 'vol. 1, fls. 25950 a vol. 2, fls. 3'. Sem fls.: 'p.'."""
    partes = [f"item {item}"] if item is not None else []
    v0 = r.get("vol") or 0
    v1 = r.get("vol_fim")
    v1 = v0 if v1 is None else v1
    if r.get("fls"):
        rot, a, b = "fls.", r["fls"], r.get("fls_fim") or r["fls"]
    else:
        rot, a, b = "p.", r["pag"], r.get("pag_fim") or r["pag"]
    if n_vol > 1 and v1 != v0:
        partes.append(f"vol. {v0 + 1}, {rot} {a} a vol. {v1 + 1}, {rot} {b}")
    else:
        faixa = f"{a}" if b == a else f"{a}-{b}"
        partes.append((f"vol. {v0 + 1}, " if n_vol > 1 else "") + f"{rot} {faixa}")
    return ", ".join(partes)


def formatar_registro(cab, cells):
    """-> (data_ordem, data_txt, item, conteudo) de uma linha de tabela."""
    cabn = [_norm(h) for h in cab]
    data_k = data_txt = None
    item = None
    partes = []
    if cabn[:2] == ["parametro", "valor"]:
        p = _linha1(cells[0]).rstrip(":")
        v = " | ".join(campos_celula(cells[1])) if len(cells) > 1 else ""
        return None, None, None, (f"{p}: {v}" if v else "")
    for k, (h, hn, c) in enumerate(zip(cab, cabn, cells)):
        if k == 0 and hn in ("item", "id", "#", "n.", "no"):
            item = _num_item(c)
            continue
        fr = campos_celula(c)
        if not fr:
            continue
        v = " | ".join(fr)
        if data_txt is None and _eh_col_data(hn):
            data_k, _ = _chave_data(v)
            data_txt = v
            continue
        partes.append(v if _RE_ROTULO.match(fr[0]) or not h else f"{h}: {v}")
    return data_k, data_txt, item, " | ".join(partes)


# ---------------------------------------------------------------- conversas

_RE_MSG = re.compile(r"^\[([^\]]*)\]\s*<([^>]*)>:?\s?(.*)$")
_RE_MSG_SIS = re.compile(r"^\[(\d{2}/\d{2}/\d{4}[^\]]*)\]:?\s?(.*)$")
_RE_CAMPO = re.compile(r"^([A-Za-zÀ-ÿ][\wÀ-ÿ ]{1,40}):\s*(.*)$")


def _linhas_conversa(regs_brutos):
    """Linhas (texto, pag, fls, vol) na ordem de leitura: 'N.' e o conteudo das demais celulas."""
    out = []
    for cells, pag, fls, vol in regs_brutos:
        it = cells[0].strip()
        if _RE_ITEM_N.match(it):
            out.append((it, pag, fls, vol))
        for c in cells[1:]:
            for l in c.split("\n"):
                l = l.strip()
                if l:
                    out.append((l, pag, fls, vol))
    # "[data] <nome" quebrado antes do ">"
    res, i = [], 0
    while i < len(out):
        l, pag, fls, vol = out[i]
        if l.startswith("[") and "<" in l and ">" not in l.split("<", 1)[1] and i + 1 < len(out) \
                and ">" in out[i + 1][0]:
            nx = out[i + 1][0]
            l = l + nx if nx.startswith(">") else l + " " + nx
            i += 1
        res.append((l, pag, fls, vol))
        i += 1
    return res


def conversas_tabela(regs_brutos):
    convs, atual, modo = [], None, None
    linhas = _linhas_conversa(regs_brutos)
    for i, (l, pag, fls, vol) in enumerate(linhas):
        if _RE_ITEM_N.match(l) and i + 1 < len(linhas) and _RE_CAMPO.match(linhas[i + 1][0]):
            atual = {"item": int(l[:-1]), "campos": {}, "participantes": [], "msgs": [],
                     "pag": pag, "pag_fim": pag, "fls": fls, "fls_fim": fls, "vol": vol, "vol_fim": vol}
            convs.append(atual)
            modo = "campos"
            continue
        if atual is None:
            continue
        atual["pag_fim"], atual["fls_fim"], atual["vol_fim"] = pag, fls or atual["fls_fim"], vol
        if modo in ("campos", "part") and l == "Participantes:":
            modo = "part"
            continue
        if modo in ("campos", "part") and (l == "Mensagens:" or l.startswith("Mensagens: ")):
            if l[10:].strip():
                atual["campos"]["Mensagens"] = l[10:].strip()
            modo = "msgs"
            continue
        if modo == "campos":
            m = _RE_CAMPO.match(l)
            if m and m.group(1).strip() == "Participantes":
                atual["participantes"].append(m.group(2).strip())
                modo = "part"
            elif m:
                atual["campos"][m.group(1).strip()] = m.group(2).strip()
            elif atual["campos"]:          # valor quebrado em duas linhas
                k = list(atual["campos"])[-1]
                atual["campos"][k] = (atual["campos"][k] + " " + l).strip()
            continue
        if modo == "part":
            if " = " in l or not atual["participantes"]:
                atual["participantes"].append(l)
            else:
                atual["participantes"][-1] += " " + l
            continue
        m = _RE_MSG.match(l)
        if m:
            atual["msgs"].append([m.group(1).strip(), m.group(2).strip(), m.group(3).strip(), []])
            continue
        m = _RE_MSG_SIS.match(l)
        if m:
            atual["msgs"].append([m.group(1).strip(), "", m.group(2).strip(), []])
            continue
        if atual["msgs"]:
            ult = atual["msgs"][-1]
            if l.startswith("Anexo:"):
                ult[3].append(l[6:].strip())
            elif l.startswith("⏫"):           # mensagem citada/encaminhada (quadro interno)
                ult[2] = (ult[2] + "\n    " + l).strip()
            else:
                ult[2] = (ult[2] + " " + l).strip()
    return convs


def _participante(p):
    ident, sep, nome = p.partition(" = ")
    if not sep:
        ident, nome = "", p
    este = "(este aparelho)" in nome
    nome = nome.replace("(este aparelho)", "").strip()
    ident = ident.strip()
    if nome.casefold() in _VAZIOS:
        nome = ""
    if ident.casefold() in _VAZIOS:
        ident = ""
    rot = f"{nome} ({ident})" if nome and ident and nome != ident else (nome or ident)
    return rot + (" [este aparelho]" if este else ""), este


def texto_conversa(cv):
    """(tipo, nome, participantes, corpo)."""
    part = [x for x in (_participante(p) for p in cv["participantes"]) if x[0].strip()]
    outros = [r for r, este in part if not este]
    ident = cv["campos"].get("Identificador", "")
    if "status@broadcast" in ident or "status" == ident.casefold():
        tipo = "CHATS_STATUS"
    elif len(part) > 2 or ident.endswith("@g.us"):
        tipo = "CHATS_GRUPOS"
    else:
        tipo = "CHATS_INDIVIDUAIS"
    nome = (outros[0] if len(outros) == 1 else
            ", ".join(outros[:4]) + (f" e mais {len(outros) - 4}" if len(outros) > 4 else "")) or \
        ident or f"conversa {cv['item']}"
    linhas, dia = [], None
    for dh, quem, txt, anexos in cv["msgs"]:
        m = base._RE_DATA_HORA.match(dh)
        data, hora = (m.group(1), m.group(2)) if m else ("", dh)
        if data != dia:
            linhas.append(f"\n=== {data or 'sem data'} ===")
            dia = data
        linhas.append(f"[{hora}] {quem or '(sistema)'}: {txt}".rstrip())
        linhas.extend(f"    <ANEXO: {a}>" for a in anexos)
    return tipo, nome, [r for r, _ in part], "\n".join(linhas).strip()


def _app_conta(titulo):
    m = base._RE_APP_CONTA.match(_titulo_limpo(re.sub(r"\s*\[\d+/\d+\]\s*$", "", titulo)))
    app = re.sub(r"\s+\d+$", "", (m.group(1) if m else titulo)).strip() or titulo
    conta = ((m.group(2) if m else "") or "").strip()
    return app, ("" if conta in ("?", "") else conta)


# ============================================================================
# Itens prontos para os lotes
# ============================================================================

class Itens:
    """Itens de uma origem, por grupo. Cada item: dict(grupo, caso, nome, categoria, texto, ref,
    arquivo, chave, app, sub) ou, nos grupos de registros, registros soltos (montados por dia ou em
    blocos na geracao)."""

    def __init__(self):
        self.itens = {}         # grupo -> [item]
        self.registros = {}     # grupo -> [registro]
        self.vazias = []        # conversas sem mensagens (item completo)
        self.tabelas = []       # resumo: (caso, titulo, grupo, n linhas)

    def add(self, g, it):
        self.itens.setdefault(g, []).append(it)

    def add_reg(self, g, r):
        self.registros.setdefault(g, []).append(r)


def processar_anexo(leitor, itens, so_linha_tempo=False):
    """Converte as tabelas lidas em itens/registros."""
    caso = leitor.nome
    n_vol = len(leitor.volumes)
    def arq(vi, vf=None):
        """Nome do PDF do volume vi (ou 'vol1.pdf, vol2.pdf' quando o item atravessa volumes)."""
        vf = vi if vf is None else vf
        return ", ".join(os.path.basename(leitor.volumes[v]) for v in range(min(vi, vf), max(vi, vf) + 1))
    sms = {}        # (tipo, chave participante) -> thread
    for tab in leitor.tabelas:
        if not tab["cab"] and not tab["linhas"]:
            continue
        if not tab["cab"]:
            tab["cab"] = [""] * max(len(c) for c, *_ in tab["linhas"])
        g, tipo = classificar(tab)
        if so_linha_tempo and g != "LINHA_DO_TEMPO":
            continue
        itens.tabelas.append((caso, tab["titulo"], g if tipo != "conversa" else g + " (conversas)",
                              len(tab["linhas"])))
        if tipo == "conversa":
            app, conta = _app_conta(tab["titulo"])
            for cv in conversas_tabela(tab["linhas"]):
                sub, nome, parts, corpo = texto_conversa(cv)
                if g == "EMAILS":
                    sub = "EMAILS"
                it = {"grupo": sub, "caso": caso, "app": app, "conta": conta, "nome": nome,
                      "categoria": tab["titulo"], "arquivo": arq(cv["vol"], cv["vol_fim"]),
                      "ref": referencia(cv, n_vol, cv["item"]),
                      "item_pdf": cv["item"], "participantes": parts, "n_msgs": len(cv["msgs"]),
                      "campos": cv["campos"], "corpo": corpo}
                it["texto"] = _texto_item_conversa(it)
                if not cv["msgs"]:
                    itens.vazias.append(it)
                else:
                    itens.add(sub, it)
            continue
        regs = _unir_continuacoes(tab["linhas"])
        cabn = [_norm(h) for h in tab["cab"]]
        if tipo in ("sms", "mms"):
            idx = {h: i for i, h in enumerate(cabn)}
            i_d = next((i for h, i in idx.items() if _eh_col_data(h)), None)
            i_t = idx.get("tipo")
            i_p = next((i for h, i in idx.items() if h.startswith("participante")), None)
            i_m = next((i for h, i in idx.items() if h.startswith("mensage") or h == "texto"), None)
            app = "SMS" if tipo == "sms" else "MMS"
            for r in regs:
                c = r["cells"]
                part = " | ".join(campos_celula(c[i_p])) if i_p is not None else ""
                pessoas = [re.sub(r"(?i)^(de|para|from|to|cc)\s*:\s*", "", x).strip()
                           for x in campos_celula(c[i_p])] if i_p is not None else []
                pessoas = [p for p in pessoas if p] or ["(participante nao informado)"]
                por_chave = {}
                for p in pessoas:
                    k = re.sub(r"\D", "", p)[-10:] or p.casefold()
                    if len(p) > len(por_chave.get(k, "")):
                        por_chave[k] = p
                chave = tuple(sorted(por_chave))
                th = sms.setdefault((app, chave), {"app": app, "pessoas": {}, "msgs": [], "caso": caso,
                                                   "titulo": tab["titulo"], "vol": r["vol"], "regs": []})
                for k, p in por_chave.items():
                    if len(p) > len(th["pessoas"].get(k, "")):
                        th["pessoas"][k] = p
                dk, dd = _chave_data(_linha1(c[i_d])) if i_d is not None else (None, None)
                tp = " ".join(campos_celula(c[i_t])) if i_t is not None else ""
                msg = "\n    ".join(l.strip() for l in (c[i_m] if i_m is not None else "").split("\n") if l.strip())
                th["msgs"].append((dk or "9999", _linha1(c[i_d]) if i_d is not None else "", tp, part, msg,
                                   _num_item(c[0])))
                th["regs"].append(r)
            continue
        if tipo == "email":
            idx = {h: i for i, h in enumerate(cabn)}
            for r in regs:
                c = r["cells"]
                item = _num_item(c[0])
                cab_l, corpo = [], ""
                for h, hn, cel in zip(tab["cab"], cabn, c):
                    if hn in ("item", "id"):
                        continue
                    if hn.startswith("mensage") or hn == "texto":
                        corpo = "\n".join(l.strip() for l in cel.split("\n") if l.strip())
                    else:
                        v = " ".join(campos_celula(cel))
                        if v:
                            cab_l.append(f"{h}: {v}")
                assunto = re.search(r"(?m)^Assunto:\s*(.+)$", corpo)
                nome = (assunto.group(1).strip()[:120] if assunto else "") or f"e-mail item {item}"
                it = {"grupo": "EMAILS", "caso": caso, "app": "E-mail", "nome": nome, "categoria": tab["titulo"],
                      "arquivo": arq(r["vol"], r["vol_fim"]), "ref": referencia(r, n_vol, item), "item_pdf": item,
                      "texto": "E-MAIL | " + " | ".join(cab_l) + f" | {tab['titulo']}, " +
                      referencia(r, n_vol, item) + "\n" + corpo}
                itens.add("EMAILS", it)
            continue
        # registros
        for r in regs:
            dk, dtxt, item, conteudo = formatar_registro(tab["cab"], r["cells"])
            if not conteudo and not dtxt:
                continue
            reg = {"grupo": g, "caso": caso, "tabela": tab["titulo"], "data": dk, "data_txt": dtxt,
                   "item": item, "conteudo": conteudo, "ref": referencia(r, n_vol, item),
                   "arquivo": arq(r["vol"], r["vol_fim"]), "cronologico": any(_eh_col_data(h) for h in cabn)}
            if g == "LOCALIZACOES":
                m = _RE_COORD.search(conteudo)
                if m:
                    reg["coord"] = (m.group(1), m.group(2))
                    reg["conteudo"] += f" | https://www.google.com/maps?q={m.group(1)},{m.group(2)}"
            itens.add_reg(g, reg)
    for (app, _), th in sms.items():
        th["pessoas"] = list(th["pessoas"].values())
        th["msgs"].sort(key=lambda m: m[0])
        linhas, dia = [], None
        for dk, dtxt, tp, part, msg, item in th["msgs"]:
            _, d = _chave_data(dtxt)
            if d != dia:
                linhas.append(f"\n=== {d or 'sem data'} ===")
                dia = d
            hora = re.search(r"\d{2}:\d{2}(:\d{2})?", dtxt or "")
            quem = f"; {part}" if len(th["pessoas"]) > 1 and part else ""
            linhas.append(f"[{hora.group(0) if hora else dtxt or '?'}] ({tp or '?'}{quem}) {msg}".rstrip())
        nome = ", ".join(th["pessoas"][:4]) + (f" e mais {len(th['pessoas']) - 4}" if len(th["pessoas"]) > 4 else "")
        sub = "CHATS_GRUPOS" if len(th["pessoas"]) > 1 else "CHATS_INDIVIDUAIS"
        r0, r1 = th["regs"][0], th["regs"][-1]
        rr = {"fls": r0["fls"], "fls_fim": r1["fls_fim"], "pag": r0["pag"], "pag_fim": r1["pag_fim"],
              "vol": r0["vol"], "vol_fim": r1["vol_fim"]}
        it = {"grupo": sub, "caso": th["caso"], "app": app, "conta": "", "nome": nome, "categoria": th["titulo"],
              "arquivo": ", ".join(arq(v) for v in sorted({x["vol"] for x in th["regs"]} |
                                                         {x["vol_fim"] for x in th["regs"]})),
              "ref": referencia(rr, n_vol), "item_pdf": None,
              "participantes": th["pessoas"], "n_msgs": len(th["msgs"]), "campos": {},
              "corpo": "\n".join(linhas).strip()}
        it["texto"] = _texto_item_conversa(it)
        itens.add(sub, it)


def _texto_item_conversa(it):
    cab = [cabecalho_conversa(it["nome"], it["grupo"] if it["grupo"] in GRUPOS_CHAT else "", it["app"],
                              len(it["participantes"]))]
    if it.get("conta"):
        cab.append(f"Conta no aparelho: {it['conta']}")
    if it["participantes"]:
        cab.append("Participantes: " + "; ".join(it["participantes"]))
    cab.append(f"Mensagens: {it['n_msgs']} | Lido do anexo {it['arquivo']}, tabela '{it['categoria']}', {it['ref']}")
    campos = " | ".join(f"{a}: {b}" for a, b in it.get("campos", {}).items() if b and a != "Mensagens")
    if campos:
        cab.append(campos)
    return "\n".join(cab) + ("\n\n" + it["corpo"] if it["corpo"] else "\n\n(conversa sem mensagens no anexo)")


def _limpar_item(t):
    """Limpeza leve (mantem o recuo das linhas de anexo/continuacao)."""
    t = _limpa(t).replace("\r\n", "\n").replace("\r", "\n")
    t = re.sub(r"[ \t]+\n", "\n", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def texto_pdf(caminho, cancelado=lambda: False):
    """Texto de um PDF comum (laudo, oficio...) com marcas de pagina; ('', paginas) se nao tiver texto."""
    import pymupdf
    partes = []
    with pymupdf.open(caminho) as d:
        n = d.page_count
        for i in range(n):
            if i % 50 == 0 and cancelado():
                raise InterruptedError("Leitura cancelada.")
            t = limpar_texto(d[i].get_text())
            if t:
                partes.append(f"[p. {i + 1}]\n{t}")
    return "\n\n".join(partes), n


# ============================================================================
# Gerador de lotes (cabecalhos do laudo)
# ============================================================================

class GeradorLaudo(base.GeradorLotes):
    def _cab_lote(self):
        return (f"LOTE {self.grupo}_{self.n:03d} - {ROTULO_GRUPO.get(self.grupo, self.grupo)}\n"
                f"Origem(ns): {', '.join(self.casos)}\n"
                f"Gerado em {agora()} por {NOME_APP} v{VERSAO} (lido diretamente dos PDFs do laudo/anexo)\n"
                "Cada item comeca com '##### ITEM'. Ao citar um fato, informe o ITEM, o CASO e a referencia "
                "(item da tabela e fls. do anexo; em anexo com varios volumes, tambem o vol., pois as fls. "
                "recomecam em cada volume) para conferencia no laudo original.\n" + "=" * 78 + "\n\n")

    @staticmethod
    def _cab_item(seq, meta, parte=None):
        suf = f" | PARTE {parte[0]}/{parte[1]}" if parte else ""
        linhas = [f"##### ITEM {seq:06d} | CASO {meta['caso']} | {meta['ref']}{suf}"]
        for rot, ch in (("Categoria", "categoria"), ("Nome", "nome"), ("Arquivo", "arquivo")):
            if meta.get(ch):
                linhas.append(f"{rot}: {meta[ch]}")
        return "\n".join(linhas) + "\n" + "-" * 40 + "\n"


# ============================================================================
# Sessao: le a ORIGEM, conta itens por grupo e exporta
# ============================================================================

class Sessao:
    ARQ_PROGRESSO = "PROGRESSO_EXTRACAO.json"

    def __init__(self, origem, cfg, log=print, status=lambda m: None):
        self.origem = os.path.abspath(origem)
        self.cfg = cfg
        self.log, self.status = log, status
        self.achados = None
        self.casos = []
        self.marcadores = []
        self.saida_atual = None
        self.vazias_info = []
        self.itens = None
        self.leitores = []
        self.pdf_texto = {}       # caminho -> (texto, paginas)
        self.lt_lida = False
        self.cancelado = lambda: False

    # ------------------------------------------------------------------ leitura
    def abrir(self):
        t0 = time.time()
        self.achados = localizar_laudos(self.origem, status=self.status)
        ap, pdfs = self.achados["aparelhos"], self.achados["pdfs"]
        if not ap and not pdfs:
            raise ValueError("Nenhum PDF encontrado na ORIGEM.\nSelecione a pasta do laudo (com os anexos) "
                             "ou um arquivo PDF.")
        self.casos = [a["chave"] for a in ap] + pdfs
        self.log(f"ORIGEM: {self.origem}")
        for a in ap:
            self.log(f"  anexo {a['nome']}: {len(a['volumes'])} volume(s) - "
                     + ", ".join(os.path.basename(v) for v in a["volumes"]))
        if pdfs:
            self.log(f"  {len(pdfs)} outro(s) PDF(s) (texto do laudo e documentos): "
                     + ", ".join(os.path.basename(p) for p in pdfs[:8]) + (" ..." if len(pdfs) > 8 else ""))
        self.itens = Itens()
        self.leitores = []
        for a in ap:
            lt = LeitorAnexo(a["nome"], a["volumes"], self.status, lambda: self.cancelado())
            ti = time.time()
            lt.ler(linha_tempo=False)
            lt.estimar_linha_tempo()
            processar_anexo(lt, self.itens)
            npag = sum(lt.paginas)
            self.log(f"  {a['nome']}: {npag} paginas, {len(lt.tabelas)} tabelas lidas em {duracao(time.time() - ti)}"
                     + (f" | linha do tempo: ~{lt.linhas_lt_estimadas} registros (lida so se marcada)"
                        if lt.faixas_lt else ""))
            lt.tabelas = []          # libera memoria (os itens ja foram montados)
            self.leitores.append(lt)
        for p in pdfs:
            try:
                self.pdf_texto[p] = texto_pdf(p, lambda: self.cancelado())
            except InterruptedError:
                raise
            except Exception as e:
                self.pdf_texto[p] = ("", 0)
                self.log(f"  [aviso] nao foi possivel ler {os.path.basename(p)}: {e}")
        self.vazias_info = list(self.itens.vazias)
        self.log(f"Leitura concluida em {duracao(time.time() - t0)}.")

    def fechar(self):
        pass

    def aplicar_vazias(self, so_se_mudou=False):
        return len(self.vazias_info)

    def contagem(self):
        c = {}
        if self.itens is None:
            return c
        for g, lst in self.itens.itens.items():
            c[g] = c.get(g, 0) + len(lst)
        for g, lst in self.itens.registros.items():
            c[g] = c.get(g, 0) + len(lst)
        if not self.cfg.get("descartar_chats_vazios", True):
            for it in self.vazias_info:
                g = it["grupo"]
                c[g] = c.get(g, 0) + 1
        lt = sum(l.linhas_lt_estimadas for l in self.leitores)
        if lt:
            c["LINHA_DO_TEMPO"] = c.get("LINHA_DO_TEMPO", 0) + lt
        texto_pdfs = sum(1 for t, _ in self.pdf_texto.values() if t)
        if texto_pdfs:
            c["LAUDO"] = texto_pdfs
        return c

    def _ler_linha_tempo(self, cancelado):
        if self.lt_lida:
            return
        for lt in self.leitores:
            if not lt.faixas_lt:
                continue
            lt.cancelado = cancelado
            lt.ler(so_linha_tempo=True)
            processar_anexo(lt, self.itens, so_linha_tempo=True)
            lt.tabelas = []
        self.lt_lida = True

    # ------------------------------------------------------------------ exportar
    @staticmethod
    def ler_progresso(pasta):
        try:
            with open(os.path.join(pasta, PASTA_CONTROLE, Sessao.ARQ_PROGRESSO), encoding="utf-8") as f:
                e = json.load(f)
            return e if str(e.get("programa", "")).startswith(NOME_APP) else None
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

    def _blocos(self, grupos_on):
        """{grupo de lote: [('item', item) | ('dia'|'bloco', [registros])]} na ordem de geracao."""
        out = {}
        descartar_vazias = self.cfg.get("descartar_chats_vazios", True)
        chats = [it for g in ("CHATS_GRUPOS", "CHATS_INDIVIDUAIS", "CHATS_STATUS")
                 for it in self.itens.itens.get(g, [])]
        if not descartar_vazias:
            chats += [it for it in self.vazias_info if it["grupo"] in GRUPOS_CHAT]
        for it in sorted(chats, key=lambda x: (x["nome"].casefold(), x["caso"], x["categoria"])):
            if it["grupo"] in grupos_on:
                out.setdefault(subgrupo_chat(it["grupo"], it["app"]), []).append(("item", it))
        if "EMAILS" in grupos_on:
            em = self.itens.itens.get("EMAILS", []) + ([it for it in self.vazias_info if it["grupo"] == "EMAILS"]
                                                       if not descartar_vazias else [])
            if em:
                out["EMAILS"] = [("item", it) for it in em]
        por_item = int(self.cfg.get("registros_por_item", 200))
        for g, regs in self.itens.registros.items():
            if g not in grupos_on or not regs:
                continue
            blocos = []
            crono = [r for r in regs if r["cronologico"]]
            outros = [r for r in regs if not r["cronologico"]]
            if crono:
                crono.sort(key=lambda r: (r["data"] or "9999", r["caso"], r["tabela"]))
                dias = {}
                for r in crono:
                    dias.setdefault(_chave_data(r["data_txt"])[1] if r["data"] else "sem data", []).append(r)
                blocos += [("dia", (d, lst)) for d, lst in dias.items()]
            if outros:
                tabs = {}
                for r in outros:
                    tabs.setdefault((r["caso"], r["tabela"]), []).append(r)
                for (caso, tab), lst in tabs.items():
                    for i in range(0, len(lst), por_item):
                        blocos.append(("bloco", (tab, lst[i:i + por_item])))
            out[g] = blocos
        if "LAUDO" in grupos_on:
            pd = [("pdf", p) for p in self.achados["pdfs"]]
            if pd:
                out["LAUDO"] = pd
        return out

    def exportar(self, destino, grupos_on, progresso=lambda *a: None, cancelado=lambda: False, retomar=None,
                 rotulo=None):
        cfg = self.cfg
        cfg["max_palavras"] = limitar_palavras_lote(cfg.get("palavras_lote", PALAVRAS_LOTE_PADRAO))
        grupos_on = set(grupos_on)
        for g in list(grupos_on):
            grupos_on.update(ALIAS_GRUPOS.get(g, ()))
        casos_norm = sorted(os.path.normcase(os.path.abspath(c)) for c in self.casos)
        cab_man = ["seq", "grupo", "lote", "parte", "total_partes", "caso", "arquivo_pdf", "tabela", "nome",
                   "referencia", "registros", "palavras", "sha256_texto", "observacao"]
        cab_desc = ["grupo", "caso", "arquivo_pdf", "tabela", "nome", "referencia", "motivo"]
        if retomar:
            saida = os.path.abspath(retomar)
            estado = self.ler_progresso(saida)
            if not estado:
                raise ValueError(f"A pasta nao contem uma extracao do {NOME_APP} que possa ser retomada:\n{saida}")
            if estado.get("situacao") == "concluida":
                raise ValueError("Esta extracao ja foi concluida; nao ha o que retomar.")
            if sorted(os.path.normcase(c) for c in estado.get("casos", [])) != casos_norm:
                raise ValueError("A extracao interrompida e de outra ORIGEM. Selecione na ORIGEM a mesma pasta/PDF:\n"
                                 + "\n".join(estado.get("casos", [])))
            cfg.update({k: v for k, v in estado.get("cfg", {}).items() if k in PADRAO})
            grupos_on = set(estado["grupos"])
            estado.setdefault("retomadas", []).append(agora())
        else:
            rotulo = rotulo or base.rotulo_extracao(self.origem, [self.origem], destino)
            raiz = os.path.join(destino, f"GeminiNotebook_{rotulo}_{datetime.datetime.now():%Y%m%d_%H%M%S}")
            saida, n = raiz, 1
            while os.path.exists(saida):
                n += 1
                saida = f"{raiz}_{n}"
            os.makedirs(os.path.join(saida, PASTA_CONTROLE), exist_ok=False)
            estado = {"programa": f"{NOME_APP} {VERSAO}", "casos": casos_norm,
                      "grupos": sorted(grupos_on, key=lambda g: ORDEM_GRUPO.get(g, 99)), "concluidos": [],
                      "inicio": agora(), "retomadas": [], "situacao": "em andamento",
                      "cfg": {k: cfg.get(k) for k in PADRAO}}
        self.saida_atual = saida
        controle = os.path.join(saida, PASTA_CONTROLE)
        arq_estado = os.path.join(controle, self.ARQ_PROGRESSO)

        def salvar_estado():
            tmp = arq_estado + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(estado, f, ensure_ascii=False, indent=2)
            os.replace(tmp, arq_estado)
        salvar_estado()

        if "LINHA_DO_TEMPO" in grupos_on and any(l.faixas_lt for l in self.leitores):
            self.log("Lendo a linha do tempo do anexo...")
            self._ler_linha_tempo(cancelado)
        blocos = self._blocos(grupos_on)
        if not blocos:
            if not retomar:
                shutil.rmtree(saida, ignore_errors=True)
                self.saida_atual = None
            raise SemItensParaExportar("Nenhum item para exportar com os grupos escolhidos.")
        concluidos = [g for g in estado["concluidos"] if g in blocos]
        pendentes = [g for g in sorted(blocos, key=lambda g: ORDEM_GRUPO.get(g, 99)) if g not in concluidos]

        man_path = os.path.join(controle, "MANIFESTO_ITENS.csv")
        desc_path = os.path.join(controle, "ITENS_DESCARTADOS.csv")
        _, linhas_man = self._ler_csv(man_path) if retomar else (None, [])
        _, linhas_desc = self._ler_csv(desc_path) if retomar else (None, [])
        linhas_man = [l for l in linhas_man if len(l) >= 14 and l[1] in concluidos]
        linhas_desc = [l for l in linhas_desc if len(l) >= 7 and l[0] in concluidos]
        for g in pendentes:
            for nome in os.listdir(saida):
                if re.fullmatch(re.escape(g) + r"_\d{3}\.txt", nome):
                    os.remove(os.path.join(saida, nome))
        vistos, seq, stats = {}, 0, {}
        for l in linhas_man:
            vistos.setdefault(l[12], int(l[0]))
            seq = max(seq, int(l[0]))
        for g in concluidos:
            ml = [l for l in linhas_man if l[1] == g]
            dl = [l for l in linhas_desc if l[0] == g]
            stats[g] = {"candidatos": len(blocos[g]), "incluidos": sum(int(l[10] or 1) for l in ml if l[3] == "1"),
                        "sem_texto": sum(1 for l in dl if not l[6].startswith("duplicado")),
                        "duplicados": sum(1 for l in dl if l[6].startswith("duplicado")),
                        "palavras": sum(int(l[11] or 0) for l in ml), "lotes": len({l[2] for l in ml})}
        arquivos = sorted((os.path.join(saida, nome) for nome in os.listdir(saida)
                           if re.fullmatch(r"([A-Z0-9_]+)_\d{3}\.txt", nome) and nome.rsplit("_", 1)[0] in concluidos),
                          key=lambda p: (ORDEM_GRUPO.get(os.path.basename(p).rsplit("_", 1)[0], 99), p))
        man = open(man_path, "w", newline="", encoding="utf-8-sig")
        wm = csv.writer(man, delimiter=";")
        wm.writerow(cab_man)
        wm.writerows(linhas_man)
        desc = open(desc_path, "w", newline="", encoding="utf-8-sig")
        wd = csv.writer(desc, delimiter=";")
        wd.writerow(cab_desc)
        wd.writerows(linhas_desc)
        if self.cfg.get("descartar_chats_vazios", True):
            for it in self.vazias_info:
                g = subgrupo_chat(it["grupo"], it["app"]) if it["grupo"] in GRUPOS_CHAT else it["grupo"]
                if grupo_base(g) in grupos_on and g not in concluidos:
                    wd.writerow([g, it["caso"], it["arquivo"], it["categoria"], it["nome"], it["ref"],
                                 "conversa vazia (sem mensagens)"])
                    blocos.setdefault(g, [])
                    if g not in pendentes and g not in concluidos:
                        pendentes.append(g)
        pendentes.sort(key=lambda g: ORDEM_GRUPO.get(g, 99))
        total = sum(len(blocos.get(g, [])) for g in pendentes)
        feitos = 0
        nomes_casos = [a["nome"] for a in self.achados["aparelhos"]] + \
            [os.path.basename(p) for p in self.achados["pdfs"]]
        self.log(("Retomando " if retomar else "Exportando ") + f"{total} itens -> {saida}")
        kml = []
        varios = len(self.achados["aparelhos"]) > 1
        try:
            for g in pendentes:
                lst = blocos.get(g, [])
                st = stats.setdefault(g, {"candidatos": 0, "incluidos": 0, "sem_texto": 0, "duplicados": 0,
                                          "palavras": 0, "lotes": 0})
                ger = GeradorLaudo(saida, g, nomes_casos, cfg["max_palavras"])
                titulos = {r["tabela"] for k, v in lst if k in ("dia", "bloco") for r in v[1]}
                prefixar = len(titulos) > 1
                self.log(f"[{g}] {len(lst)} itens")
                try:
                    for tipo, v in lst:
                        if cancelado():
                            raise InterruptedError("Exportacao cancelada pelo usuario.")
                        feitos += 1
                        if feitos % 20 == 0 or feitos == total:
                            progresso(feitos, total, f"{g}: {feitos}/{total}")
                        if tipo == "item":
                            it = v
                            st["candidatos"] += 1
                            texto = _limpar_item(it["texto"])
                            meta = {"caso": it["caso"], "ref": it["ref"], "categoria": it["categoria"],
                                    "nome": f"{it['app']} - {it['nome']}" if g != "EMAILS" else it["nome"],
                                    "arquivo": it["arquivo"]}
                            regs_n, obs = 1, ""
                        elif tipo == "pdf":
                            texto, npag = self.pdf_texto.get(v, ("", 0))
                            st["candidatos"] += 1
                            meta = {"caso": os.path.basename(v), "ref": f"{npag} pagina(s)", "categoria": "PDF",
                                    "nome": os.path.basename(v), "arquivo": v}
                            regs_n, obs = 1, ""
                            if not texto:
                                st["sem_texto"] += 1
                                wd.writerow([g, meta["caso"], v, "PDF", meta["nome"], meta["ref"],
                                             "PDF sem texto (digitalizado; o programa nao faz OCR)"])
                                continue
                        else:
                            rotulo_b, regs = v
                            st["candidatos"] += len(regs)
                            linhas = []
                            for r in regs:
                                sha = sha256_texto(f"{r['caso']}|{r['tabela']}|{r['data_txt']}|{r['conteudo']}")
                                if cfg["deduplicar"] and sha in vistos:
                                    st["duplicados"] += 1
                                    wd.writerow([g, r["caso"], r["arquivo"], r["tabela"], "", r["ref"],
                                                 f"duplicado (ITEM {vistos[sha]:06d})" if vistos[sha] else
                                                 "duplicado"])
                                    continue
                                vistos[sha] = seq + 1
                                pref = f"{r['tabela']}: " if prefixar and tipo == "dia" else ""
                                ref = r["ref"] + (f", {r['caso']}" if varios else "")
                                if tipo == "dia":
                                    linhas.append(f"[{r['data_txt'] or 'sem data'}] {pref}{r['conteudo']} ({ref})")
                                else:
                                    linhas.append(f"{pref}{r['conteudo']} ({ref})")
                                if r.get("coord"):
                                    kml.append((r["coord"][0], r["coord"][1], r["data_txt"] or r["tabela"],
                                                f"{r['tabela']}: {r['conteudo']} ({ref})", f"anexo {r['caso']}"))
                            if not linhas:
                                continue
                            texto = "\n".join(linhas)
                            regs_n = len(linhas)
                            casos_b = sorted({r["caso"] for r in regs})
                            if tipo == "dia":
                                nome = f"Registros de {rotulo_b}"
                                cat = ", ".join(sorted(titulos))[:200]
                            else:
                                a_ = regs[0]["item"]
                                b_ = regs[-1]["item"]
                                nome = f"{rotulo_b}" + (f" - itens {a_} a {b_}" if a_ is not None else "")
                                cat = rotulo_b
                            meta = {"caso": ", ".join(casos_b), "ref": f"referencia em cada linha ({regs_n} registro"
                                    f"{'s' if regs_n > 1 else ''})", "categoria": cat, "nome": nome,
                                    "arquivo": ", ".join(sorted({a for r in regs for a in r["arquivo"].split(", ")}))[:300]}
                            obs = ""
                        if len(texto) < cfg["min_caracteres"]:
                            st["sem_texto"] += 1
                            wd.writerow([g, meta["caso"], meta["arquivo"], meta["categoria"], meta["nome"],
                                         meta["ref"], "sem texto"])
                            continue
                        sha = sha256_texto(texto)
                        if tipo in ("item", "pdf") and cfg["deduplicar"] and sha in vistos:
                            st["duplicados"] += 1
                            wd.writerow([g, meta["caso"], meta["arquivo"], meta["categoria"], meta["nome"],
                                         meta["ref"], f"duplicado (ITEM {vistos[sha]:06d})"])
                            continue
                        seq += 1
                        vistos[sha] = seq
                        for lote, parte, tot, pal in ger.adicionar(seq, meta, texto):
                            st["palavras"] += pal
                            wm.writerow([seq, g, lote, parte, tot, meta["caso"], meta["arquivo"], meta["categoria"],
                                         meta["nome"], meta["ref"], regs_n, pal, sha, obs])
                        st["incluidos"] += regs_n
                finally:
                    ger.fechar()
                    st["lotes"] = len(ger.arquivos)
                    arquivos += ger.arquivos
                    man.flush()
                    desc.flush()
                    self.log(f"[{g}] incluidos {st['incluidos']} | sem texto {st['sem_texto']}"
                             f" | duplicados {st['duplicados']} | lotes {st['lotes']}")
                if g == "LOCALIZACOES" and kml:
                    gravar_kml(os.path.join(controle, "LOCALIZACOES.kml"), kml,
                               f"Localizacoes - {', '.join(nomes_casos)}")
                    self.log(f"[LOCALIZACOES] {len(kml)} pontos em {os.path.join(PASTA_CONTROLE, 'LOCALIZACOES.kml')}")
                estado["concluidos"].append(g)
                salvar_estado()
        finally:
            man.close()
            desc.close()

        with open(os.path.join(controle, "HASHES_SHA256_LOTES.txt"), "w", encoding="utf-8") as fh:
            for a in arquivos:
                fh.write(f"{sha256_arquivo(a)}  {os.path.basename(a)}\n")
        larg = max([19] + [len(g) + 1 for g in stats])
        rel = [f"RELATORIO DE EXTRACAO - {NOME_APP} (laudo PDF -> Gemini Notebook)", f"Versao: {VERSAO}",
               f"Operador (usuario do SO): {getpass.getuser()} | Estacao: {platform.node()}",
               f"Inicio: {estado['inicio']} | Fim: {agora()}"]
        if estado.get("retomadas"):
            rel.append(f"Extracao interrompida e retomada em: {', '.join(estado['retomadas'])}")
        rel.append(f"Origem: {self.origem}")
        for a, lt in zip(self.achados["aparelhos"], self.leitores):
            rel.append(f"Anexo {a['nome']}: {len(a['volumes'])} volume(s), {sum(lt.paginas)} paginas")
            for v, npg in zip(a["volumes"], lt.paginas):
                rel.append(f"    {v} ({npg} paginas)")
        for p in self.achados["pdfs"]:
            t, n = self.pdf_texto.get(p, ("", 0))
            rel.append(f"PDF {p} ({n} paginas{'' if t else ', sem texto'})")
        rel += [f"Grupos selecionados: {', '.join(sorted(grupos_on & {g[0] for g in GRUPOS}, key=lambda g: ORDEM_GRUPO.get(g, 99)))}",
                f"Chats vazios (sem mensagens): {len(self.vazias_info)} - " + (
                    "descartados (listados em ITENS_DESCARTADOS.csv)" if cfg.get("descartar_chats_vazios", True)
                    else "incluidos nos lotes, so com cabecalho e participantes"),
                f"Max. palavras/lote: {cfg['max_palavras']} (contando tambem as separadas por pontuacao) e "
                f"{LOTE_MAX_CARACTERES} caracteres (limite do Gemini Notebook: {LIMITE_PALAVRAS_GEMINI} palavras ou "
                f"200 MB) | Min. caracteres/item: {cfg['min_caracteres']} | Deduplicacao por conteudo: "
                f"{'SIM' if cfg['deduplicar'] else 'NAO'} | Registros por item (tabelas sem data): "
                f"{cfg.get('registros_por_item', 200)}",
                "", f"{'GRUPO':<{larg}}{'CANDIDATOS':>11}{'INCLUIDOS':>11}{'SEM TEXTO':>11}"
                f"{'DUPLICADOS':>11}{'PALAVRAS':>12}{'LOTES':>7}"]
        for g in sorted(stats, key=lambda x: ORDEM_GRUPO.get(x, 99)):
            s = stats[g]
            rel.append(f"{g:<{larg}}{s['candidatos']:>11}{s['incluidos']:>11}{s['sem_texto']:>11}"
                       f"{s['duplicados']:>11}{s['palavras']:>12}{s['lotes']:>7}")
        rel += ["", f"Total de lotes (fontes para o Gemini Notebook): {len(arquivos)}"]
        if len(arquivos) > int(cfg.get("limite_fontes", 300)):
            rel.append(f"ATENCAO: {len(arquivos)} lotes excedem {cfg.get('limite_fontes', 300)} fontes por "
                       "notebook; distribua os grupos em mais de um notebook.")
        rel += ["", "TABELAS LIDAS DOS ANEXOS (anexo | tabela | grupo de lote | linhas):"]
        for caso, tit, g, n in self.itens.tabelas:
            rel.append(f"  {caso} | {tit} | {g} | {n}")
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
# MultiExtracao: varias origens em sequencia, cada uma na sua pasta
# ============================================================================

def multiextracao(origens, destino, grupos, cfg, log=print, status=lambda m: None,
                  progresso=lambda *a: None, cancelado=lambda: False, sessao=None, ao_abrir=None):
    lista = [(nome, os.path.abspath(pasta)) for nome, pasta in origens]
    rotulos = rotulos_distintos([(p, [p]) for _, p in lista], destino)
    resultados, total = [], len(lista)
    for i, ((nome, pasta), rot) in enumerate(zip(lista, rotulos)):
        res = {"nome": nome, "pasta": pasta, "saida": None, "lotes": 0, "situacao": ""}
        resultados.append(res)
        if cancelado():
            res["situacao"] = "nao processada (geracao cancelada)"
            continue
        log(f"===== MultiExtracao {i + 1}/{total}: {nome} - {pasta}")
        try:
            if sessao is None or os.path.normcase(sessao.origem) != os.path.normcase(pasta):
                sessao = None
                status(f"MultiExtracao {i + 1}/{total} - {nome}: lendo os PDFs...")
                nova = Sessao(pasta, cfg, log, status)
                nova.cancelado = cancelado
                nova.abrir()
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


# ============================================================================
# Interface grafica (mesmo visual do Extrator4Iped)
# ============================================================================

def iniciar_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    # fontes do Windows; no Linux trocadas pelas equivalentes instaladas (escolher_fontes, ao criar a janela)
    FONTE = {"ui": "Segoe UI", "mono": "Consolas", "simb": "Segoe UI Symbol"}

    def escolher_fontes(root):
        from tkinter import font as tkfont
        fam = {f.casefold(): f for f in tkfont.families(root)}

        def prim(*nomes):
            return next((fam[n.casefold()] for n in nomes if n.casefold() in fam), None)

        FONTE["ui"] = prim("Segoe UI", "Noto Sans", "Ubuntu", "Liberation Sans", "Cantarell", "DejaVu Sans",
                           "FreeSans", "Nimbus Sans") or "Helvetica"
        FONTE["mono"] = prim("Consolas", "DejaVu Sans Mono", "Noto Sans Mono", "Ubuntu Mono", "Liberation Mono",
                             "FreeMono", "Nimbus Mono PS") or "Courier"
        FONTE["simb"] = prim("Segoe UI Symbol", "DejaVu Sans", "Noto Sans Symbols2", "Symbola") or FONTE["ui"]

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
                                         font=(FONTE["ui"], 15, "bold" if negrito else "normal"))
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
                if os.name == "nt":
                    r.iconbitmap(default=caminho_recurso("icone.ico"))  # 🕵️ detetive com lupa
                else:
                    self._icone = tk.PhotoImage(file=caminho_recurso("icone.png"))
                    r.iconphoto(True, self._icone)
            except tk.TclError:
                pass
            r.geometry("1200x720")         # tamanho ao sair do modo maximizado
            r.minsize(1200, 680)
            try:
                r.state("zoomed")          # abre maximizada
            except tk.TclError:
                def maximizar():  # Linux (X11): o Tk 8.6 so atende depois que a janela aparece
                    try:
                        r.attributes("-zoomed", True)
                    except tk.TclError:
                        pass
                maximizar()
                r.after(150, maximizar)
            r.configure(bg=COR_FUNDO)

            menu = tk.Menu(r)
            m_ini = tk.Menu(menu, tearoff=0)
            m_ini.add_command(label="Origem: pasta do laudo (com os anexos)...", command=self.escolher_origem)
            m_ini.add_command(label="Origem: arquivo PDF...", command=self.escolher_origem_pdf)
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
            m_cfg.add_command(label="Parâmetros dos lotes...", command=self.configuracoes)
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
                self.img_fundo = tk.PhotoImage(file=caminho_recurso("fundo_laudo.png"))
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
                                     fill=COR_DESTAQUE, font=(FONTE["ui"], 9, "bold"), text=var.get())
                itens_faixa = [i1]
                if sub is not None:
                    i2, _ = texto_painel(tela, x_txt + 8, y + 44, tags=tags, anchor="nw",
                                         width=self._larg_caminho, fill="#e0e0e0", font=(FONTE["ui"], 8),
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
                             font=(FONTE["ui"], 10, "bold"), tags=("bt_multi", "linha_multi", COL))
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
            fonte_lin = (FONTE["ui"], 9)
            borda = tela.create_rectangle(x_painel, y0, x_painel + 600, y0 + 400, fill=COR_BOTAO,
                                          outline="#4a4a4a", width=2)
            titulo_quadro, _ = texto_painel(tela, x_painel + 14, y0 + 14, anchor="nw", tags=("quadro_fixo",),
                                            text="ORIGENS DOS LOTES",
                             fill=COR_DESTAQUE, font=(FONTE["ui"], 11, "bold"))
            col_arq = [texto_painel(tela, 0, y0 + 46, anchor="nw", text="arquivo gerado", fill=COR_DESTAQUE,
                                        font=(FONTE["ui"], 8))]
            col_qtd = [texto_painel(tela, 0, y0 + 46, anchor="ne", text="itens", fill=COR_DESTAQUE,
                                        font=(FONTE["ui"], 8))]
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
                                         font=(FONTE["simb"], 10, "bold"), tags=(tag, "quadro_fixo"))
                texto_painel(tela, x_painel + 38, y + 10, anchor="w", text=rot, fill=COR_DESTAQUE,
                                 font=fonte_lin, tags=(tag, "quadro_fixo"))
                col_arq.append(texto_painel(tela, 0, y + 10, anchor="w", text=arq_exemplo(cod),
                                                fill=COR_DESTAQUE, font=(FONTE["mono"], 9)))
                qtd, tag_qtd = texto_painel(tela, 0, y + 10, anchor="e", text="–", fill=COR_DESTAQUE,
                                                font=(FONTE["mono"], 9, "bold"))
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
                                            font=(FONTE["simb"], 10, "bold"), tags=(tag, "quadro_fixo"))
            ROTULO_VAZIAS = "Descartar chats vazios"
            texto_painel(tela, xb + 24, y_opc + 10, anchor="w", text=ROTULO_VAZIAS, fill=COR_DESTAQUE,
                         font=fonte_lin, tags=(tag, "quadro_fixo"))
            arq_vazias, tag_arq_vazias = texto_painel(tela, 0, y_opc + 10, anchor="w", text="",
                                                      fill=COR_DESTAQUE, font=(FONTE["mono"], 9))
            col_arq.append((arq_vazias, tag_arq_vazias))
            qtd_vazias, tag_qtd_vazias = texto_painel(tela, 0, y_opc + 10, anchor="e", text="–",
                                                      fill=COR_DESTAQUE, font=(FONTE["mono"], 9, "bold"))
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
                                                  anchor="nw", tags=("quadro_fixo",), text="", fill=COR_DESTAQUE, font=(FONTE["ui"], 8),
                                                  width=480)
            self.lbl_filtro = TextoTela(tela, filtro, tag_filtro)

            from tkinter import font as tkfont
            larg_rotulo = max([tkfont.Font(font=fonte_lin).measure(rot) for _, rot, _ in GRUPOS] +
                              [RECUO + tkfont.Font(font=fonte_lin).measure(ROTULO_VAZIAS)])
            larg_arq = max(tkfont.Font(font=(FONTE["mono"], 9)).measure(t) for t in
                           [arq_exemplo(cod) for cod, _, _ in GRUPOS] + ["ITENS_DESCARTADOS.csv",
                                                                       "no lote do aplicativo"])
            larg_qtd = tkfont.Font(font=(FONTE["mono"], 9, "bold")).measure("000.000")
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
            self.lbl_status = tk.Label(base, text="Selecione a ORIGEM: a pasta do laudo (com os anexos PDF) ou um arquivo PDF.",
                                       bg=COR_FUNDO, fg=COR_SUAVE, font=(FONTE["ui"], 9), anchor="w")
            self.lbl_status.pack(fill="x", pady=(2, 0))
            flog = tk.Frame(inferior, bg=COR_FUNDO)
            flog.pack(fill="both", expand=True, padx=12, pady=(0, 10))
            self.txt_log = tk.Text(flog, height=7, bg=COR_LOG, fg="#2b2b2b", insertbackground="black",
                                   font=(FONTE["mono"], 9), relief="solid", bd=1, highlightthickness=0,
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
            tela.create_text(x0 + 236 - 15, y + 13, text="✕", fill=COR_DESTAQUE, font=(FONTE["ui"], 10, "bold"),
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
            pasta = self._pedir_origem(o["nome"])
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
            o["sub"].set(self._resumo_pdfs(pasta) + "  |  lida ao GERAR LOTES")
            self.log(f"{o['nome']}: {pasta} - sera lida e extraida ao GERAR LOTES")
            if self.sessao_origem is o:      # trocou a pasta da origem cujo caso estava aberto
                self._trocar_para_origem1()
            self._atualizar_cabecalho_itens()

        def _validar_origem(self, pasta, o):
            """[pasta ou PDF] se a ORIGEM tiver PDF, ou [] (com a mensagem ao usuario)."""
            if not self._contar_pdfs(pasta):
                messagebox.showerror("Origem inválida",
                                     "Nenhum arquivo PDF encontrado nesta ORIGEM.\n"
                                     "Selecione a pasta do laudo (com os anexos PDF) ou um arquivo PDF.")
                return []
            casos = [pasta]
            for oo in self.origens:
                if oo is not o and oo["pasta"] and os.path.normcase(oo["pasta"]) == os.path.normcase(pasta):
                    messagebox.showerror(o["nome"], f"Esta pasta já está na {oo['nome']}.")
                    return []
            if self.destino and any(self._dentro(self.destino, c) for c in casos):
                messagebox.showerror(o["nome"], "O DESTINO atual fica dentro desta pasta do laudo. "
                                     "Escolha outro DESTINO ou outra origem.")
                return []
            return casos

        @staticmethod
        def _contar_pdfs(pasta, limite=5000):
            if os.path.isfile(pasta):
                return 1 if pasta.lower().endswith(".pdf") else 0
            n = 0
            for raiz, dirs, arqs in os.walk(pasta):
                n += sum(1 for a in arqs if a.lower().endswith(".pdf"))
                if n >= limite:
                    break
            return n

        def _resumo_pdfs(self, pasta):
            if os.path.isfile(pasta):
                return "arquivo PDF"
            n = self._contar_pdfs(pasta)
            return f"{n:,} PDF(s) na pasta".replace(",", ".")

        def _pedir_origem(self, nome, pdf=False):
            if pdf:
                return filedialog.askopenfilename(title=f"{nome} - arquivo PDF do laudo ou do anexo",
                                                  filetypes=[("PDF", "*.pdf" if os.name == "nt" else "*.pdf *.PDF")],
                                                  initialdir=self.cfg.get("ultima_origem", ""))
            return filedialog.askdirectory(title=f"{nome} - pasta do laudo (com os anexos PDF)",
                                           initialdir=self.cfg.get("ultima_origem", ""))

        @staticmethod
        def _dentro(pasta, caso):
            pasta, caso = os.path.normcase(os.path.abspath(pasta)), os.path.normcase(os.path.abspath(caso))
            return pasta == caso or pasta.startswith(caso + os.sep)

        def _trocar_para_origem1(self):
            """Descarta a leitura de outra origem e rele a ORIGEM, para a contagem do quadro."""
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
            """Le os PDFs da origem o e mostra a contagem no quadro."""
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
                    self.status(f"Lendo os PDFs da {o['nome']} (anexos grandes podem levar alguns minutos)...")
                    try:
                        s.abrir()
                    except BaseException:
                        s.fechar()
                        raise
                    s.aplicar_vazias(so_se_mudou=True)   # opcao alterada enquanto o caso abria
                    self.sessao, self.sessao_origem = s, o
                    cont = s.contagem()
                    total = sum(n for g, n in cont.items() if g != "LINHA_DO_TEMPO")
                    self.log(f"Leitura concluida: {total} itens/registros.")
                    self.status(f"PDFs lidos: {total} itens/registros. Escolha o DESTINO e clique em GERAR LOTES.")
                    resumo = self._resumo_achados(s)

                    def ui():
                        o["sub"].set(resumo)
                        self._mostrar_contagem(cont)
                        self._atualizar_cabecalho_itens()
                        self.bt_gerar.habilitar(True)
                    self.na_ui(ui)
                finally:
                    self.na_ui(lambda: (self.barra.stop(), self.barra.config(mode="determinate", value=0)))
            self.em_segundo_plano(run)

        # ------------------------------------------------------------ ORIGEM
        @staticmethod
        def _resumo_achados(s):
            ap, pdfs = s.achados["aparelhos"], s.achados["pdfs"]
            partes = [f"{len(ap)} anexo(s): " + ", ".join(
                a["nome"] + (f" ({len(a['volumes'])} volumes)" if len(a["volumes"]) > 1 else "") for a in ap[:4])
                + (" ..." if len(ap) > 4 else "")] if ap else []
            if pdfs:
                partes.append(f"{len(pdfs)} outro(s) PDF(s)")
            return "  |  ".join(partes) or "nenhum PDF legível"

        def escolher_origem_pdf(self):
            self.escolher_origem(pdf=True)

        def escolher_origem(self, pdf=False):
            if self.ocupado:
                messagebox.showinfo("Aguarde", "Há uma operação em andamento.")
                return
            pasta = self._pedir_origem("ORIGEM", pdf)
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
            self.lbl_casos.set(self._resumo_pdfs(pasta) + "  |  lendo...")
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
            if not self.sessao:      # PDFs ainda sendo lidos (ou ORIGEM nao escolhida): aplicada depois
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
                messagebox.showerror("Destino", "O destino não pode ficar dentro da pasta do laudo (ORIGEM).")
                return
            self.destino = pasta
            self.lbl_destino.set(pasta)
            self.cfg["ultimo_destino"] = pasta
            salvar_config(self.cfg)

        def abrir_destino(self):
            if not (self.destino and os.path.isdir(self.destino)):
                return
            if os.name == "nt":
                os.startfile(self.destino)
                return
            cmd = next(([c] for c in ("xdg-open",) if shutil.which(c)), None) or \
                (["gio", "open"] if shutil.which("gio") else None)
            if cmd:
                env = dict(os.environ)
                if getattr(sys, "frozen", False):  # o executavel do PyInstaller troca LD_LIBRARY_PATH
                    if "LD_LIBRARY_PATH_ORIG" in env:
                        env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
                    else:
                        env.pop("LD_LIBRARY_PATH", None)
                try:
                    subprocess.Popen(cmd + [self.destino], env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except OSError:
                    pass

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
                messagebox.showwarning("Origem", "Selecione a ORIGEM e aguarde a leitura dos PDFs.")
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
                    f"\n\nDestino: {self.destino}\nCada origem gera a sua pasta GeminiNotebook_<caminho da origem>_<data>. "
                    "As origens de lote marcadas no quadro valem para todas. Uma origem é lida por vez."):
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
                        texto += ("\n\nUma origem interrompida pode ser retomada: selecione a mesma pasta na "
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
                messagebox.showwarning("Retomar", "Primeiro selecione na ORIGEM a mesma pasta (ou PDF) da extração "
                                       "interrompida e aguarde a leitura.")
                return
            pasta = filedialog.askdirectory(title="Selecione a pasta GeminiNotebook_... da extração interrompida",
                                            initialdir=self.destino or "")
            if not pasta:
                return
            estado = Sessao.ler_progresso(pasta)
            if not estado:
                messagebox.showerror("Retomar", f"Esta pasta não é uma extração do {NOME_APP} que possa ser "
                                     "retomada.\nSelecione a pasta GeminiNotebook_<caminho da origem>_<data>.")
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
            vs = {"pal": tk.StringVar(value=f"{limitar_palavras_lote(self.cfg.get('palavras_lote')):,}".replace(",", ".")),
                  "min": tk.StringVar(value=str(self.cfg["min_caracteres"])),
                  "fontes": tk.StringVar(value=str(self.cfg["limite_fontes"])),
                  "regs": tk.StringVar(value=str(self.cfg.get("registros_por_item", 200))),
                  "dedup": tk.BooleanVar(value=self.cfg["deduplicar"])}
            frm = tk.Frame(d, bg=COR_FUNDO, padx=14, pady=12)
            frm.pack(fill="both", expand=True)

            def lbl(t, row):
                tk.Label(frm, text=t, bg=COR_FUNDO, fg=COR_TEXTO, font=(FONTE["ui"], 9)).grid(
                    row=row, column=0, sticky="w", pady=3)
            tk.Label(frm, text="Lotes", bg=COR_FUNDO, fg=COR_TITULO, font=(FONTE["ui"], 10, "bold")).grid(
                row=0, column=0, columnspan=3, sticky="w", pady=(8, 2))
            lbl("Palavras por lote (de 100.000 a 500.000; padrão 200.000):", 1)
            ttk.Entry(frm, textvariable=vs["pal"], width=12).grid(row=1, column=1, sticky="w")
            lbl("Mín. caracteres por item:", 2)
            ttk.Entry(frm, textvariable=vs["min"], width=12).grid(row=2, column=1, sticky="w")
            lbl("Registros por item nas tabelas sem data (contatos, arquivos...):", 3)
            ttk.Entry(frm, textvariable=vs["regs"], width=12).grid(row=3, column=1, sticky="w")
            lbl("Limite de fontes por notebook (aviso):", 4)
            ttk.Entry(frm, textvariable=vs["fontes"], width=12).grid(row=4, column=1, sticky="w")
            tk.Checkbutton(frm, text="Remover registros e itens com conteúdo idêntico (duplicados)",
                           variable=vs["dedup"], bg=COR_FUNDO, fg=COR_TEXTO, selectcolor="white",
                           activebackground=COR_FUNDO, activeforeground=COR_TITULO).grid(
                row=5, column=0, columnspan=3, sticky="w")

            def ok():
                try:
                    pal = int(vs["pal"].get().replace(".", "").replace(" ", ""))
                    novo = {"min_caracteres": int(vs["min"].get()), "limite_fontes": int(vs["fontes"].get()),
                            "registros_por_item": max(1, int(vs["regs"].get()))}
                except ValueError:
                    messagebox.showerror("Erro", "Valores numéricos inválidos.", parent=d)
                    return
                if not PALAVRAS_LOTE_MIN <= pal <= PALAVRAS_LOTE_MAX:
                    messagebox.showerror("Erro", "Palavras por lote: informe de 100.000 a 500.000 "
                                         "(padrão 200.000).", parent=d)
                    return
                novo["palavras_lote"] = pal
                novo["deduplicar"] = vs["dedup"].get()
                self.cfg.update(novo)
                salvar_config(self.cfg)
                d.destroy()
            bt = tk.Frame(frm, bg=COR_FUNDO)
            bt.grid(row=13, column=0, columnspan=3, sticky="e", pady=(12, 0))
            ttk.Button(bt, text="Cancelar", command=d.destroy).pack(side="right", padx=4)
            ttk.Button(bt, text="Salvar", command=ok).pack(side="right")

        def ajuda(self):
            messagebox.showinfo("Como usar", (
                "1. ORIGEM: selecione a pasta do laudo (a que contém o laudo e a pasta Anexo com os PDFs "
                "dos aparelhos) ou, no menu Iniciar, um único arquivo PDF. Anexos em vários volumes (_1, _2...) "
                "são lidos juntos, como um único aparelho. Cópias divididas (pastas *_PARTES_*) e o manual "
                "FERA.pdf são ignorados.\n\n"
                "2. Aguarde a leitura dos PDFs e a contagem por origem (conversas, chamadas, contatos...). "
                "Anexos com dezenas de milhares de páginas levam alguns minutos.\n\n"
                "3. DESTINO: pasta onde será criada a subpasta GeminiNotebook_<caminho da origem>_<data>.\n\n"
                "MultiExtração: o botão \"+ MultiExtração\" acrescenta ORIGEM 2, ORIGEM 3... (outros laudos); "
                "GERAR LOTES processa todas, uma após a outra, cada uma na sua pasta.\n\n"
                "4. Marque as origens desejadas e clique em GERAR LOTES. A \"Linha do tempo\" repete o que já "
                "está nas outras origens e vem desmarcada.\n\n"
                "5. No Gemini Notebook, carregue os lotes .txt da pasta gerada. A subpasta controle_da_extracao "
                "(relatório, manifesto, hashes e LOCALIZACOES.kml) não deve ser carregada.\n\n"
                "Cada registro traz o item da tabela e as fls. do anexo, para conferência no laudo. Em anexo com "
                "vários volumes (_1, _2...) traz também o volume, pois as fls. recomeçam em cada um: "
                "(item 45531, vol. 2, fls. 2).\n\n"
                "Os lotes respeitam o limite do Gemini Notebook (500.000 palavras ou 200 MB por fonte): cada lote "
                "tem até o número de palavras escolhido em Configurações > Palavras por lote (padrão 200.000; "
                "de 100.000 a 500.000), contando também as separadas por pontuação, e no máximo 2,5 milhões "
                "de caracteres, para tabelas densas, sem espaços, também serem aceitas.\n\n"
                "Tudo roda nesta estação, sem internet; os PDFs são apenas lidos."))

        def sobre(self):
            messagebox.showinfo("Sobre", f"{NOME_APP} v{VERSAO} - Laudo PDF ▸ Gemini Notebook\n"
                                "Contato, sugestões/melhorias: inv.elsilva@pc.pr.gov.br\n\n"
                                "Lê os PDFs do laudo e dos anexos de extração de celular (tabelas de conversas, "
                                "SMS, chamadas, contatos, localizações, navegação, agenda, eventos, arquivos...) "
                                "e gera lotes .txt por origem para o Gemini Notebook, sem precisar do IPED.\n"
                                "Execução 100% local.")

        def _fechar(self):
            if self.exportando and not messagebox.askyesno("Sair", "Há uma geração em andamento. Sair mesmo assim?"):
                return
            self.cancelar.set()
            if self.sessao:
                self.sessao.fechar()
            self.root.destroy()

    root = tk.Tk()
    if os.name != "nt":
        escolher_fontes(root)
    App(root)
    root.mainloop()



# ============================================================================
# Linha de comando
# ============================================================================

def main_cli(argv):
    ap = argparse.ArgumentParser(description=f"{NOME_APP} {VERSAO} - lotes .txt do laudo PDF para o Gemini Notebook")
    ap.add_argument("--origem", required=True, action="append",
                    help="pasta do laudo (com os anexos) ou arquivo PDF; repita para MultiExtracao")
    ap.add_argument("--destino", default="", help="pasta onde sera criada a subpasta de lotes")
    ap.add_argument("--retomar", default=None, help="pasta GeminiNotebook_... de uma extracao interrompida")
    ap.add_argument("--grupos", default="", help="ex.: CHATS,CHAMADAS,CONTATOS (padrao: selecao padrao)")
    ap.add_argument("--max-palavras", type=int,
                    help="palavras por lote, de 100000 a 500000 (padrao 200000)")
    ap.add_argument("--incluir-chats-vazios", action="store_true")
    ap.add_argument("--listar", action="store_true", help="so le a ORIGEM e mostra a contagem por grupo")
    a = ap.parse_args(argv)
    cfg = dict(PADRAO)
    cfg["descartar_chats_vazios"] = not a.incluir_chats_vazios
    if a.max_palavras is not None:
        cfg["palavras_lote"] = a.max_palavras
    grupos = [g.strip().upper() for g in a.grupos.split(",") if g.strip()] or [g for g, _, on in GRUPOS if on]
    grupos = [x for g in grupos for x in ALIAS_GRUPOS.get(g, (g,))]

    def log(m):
        print(f"[{datetime.datetime.now():%H:%M:%S}] {m}", flush=True)
    ultimo = [0]

    def prog(n, tot, msg):
        if n == tot or time.time() - ultimo[0] > 5:
            ultimo[0] = time.time()
            log(msg)

    def status(m):
        if time.time() - ultimo[0] > 10:
            ultimo[0] = time.time()
            log(m)
    if len(a.origem) > 1:
        if a.retomar or not a.destino:
            ap.error("MultiExtracao: informe --destino (a retomada e feita com uma --origem por vez)")
        res, _ = multiextracao([(f"ORIGEM {i}" if i > 1 else "ORIGEM", o) for i, o in enumerate(a.origem, 1)],
                               a.destino, grupos, cfg, log, status, prog)
        print(resumo_multiextracao(res))
        return 0 if all(r["situacao"] == "concluida" for r in res) else 1
    s = Sessao(a.origem[0], cfg, log, status)
    s.abrir()
    for g, n in sorted(s.contagem().items(), key=lambda x: ORDEM_GRUPO.get(x[0], 99)):
        log(f"  {g:<19} {n:>8} itens")
    if a.listar:
        return 0
    if not a.retomar and not a.destino:
        ap.error("informe --destino (ou --retomar <pasta da extracao interrompida>)")
    saida, _, _ = s.exportar(a.destino, grupos, prog, retomar=a.retomar)
    print(open(os.path.join(saida, PASTA_CONTROLE, "RELATORIO_EXTRACAO.txt"), encoding="utf-8").read())
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(main_cli(sys.argv[1:]))
    iniciar_gui()
