#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Gera fundo_laudo.png: mosaico com o nome Extrator4Laudo como marca d'agua sobre o fundo
branco da interface (linhas deslocadas, como tijolos). O "4" sai no ambar da interface; abaixo
do nome, "LAUDO PDF 4 GEMINI NOTEBOOK" em letra pequena e negrito. Usado apenas no build (requer Pillow e as
fontes Segoe UI do Windows); o executavel so le o PNG pronto.

Uso: python gerar_fundo.py
"""
import os

from PIL import Image, ImageDraw, ImageFont

COR_FUNDO = (0xFF, 0xFF, 0xFF)
COR_NOME = (0x4F, 0x5F, 0x76)      # cinza-azulado (distinto do verde-escuro dos textos da tela)
COR_QUATRO = (0xE0, 0x9A, 0x10)    # ambar da interface
COR_SUB = (0x5A, 0x5A, 0x5A)
OPACIDADE = {"nome": 0.30, "quatro": 0.62, "sub": 0.34}
LARGURA, ALTURA = 2560, 1600
PASSO_X, PASSO_Y = 320, 72          # celulas lado a lado, preenchendo todo o fundo; linhas deslocadas
FONTES = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")


def fonte(arquivo, tamanho):
    return ImageFont.truetype(os.path.join(FONTES, arquivo), tamanho)


def marca():
    """Desenha uma celula da marca d'agua (RGBA, fundo transparente), centralizada."""
    f_nome, f_sub = fonte("segoeuib.ttf", 24), fonte("segoeuib.ttf", 9)
    partes = [("Extrator", COR_NOME, OPACIDADE["nome"]), ("4", COR_QUATRO, OPACIDADE["quatro"]),
              ("Laudo", COR_NOME, OPACIDADE["nome"])]
    sub = "  ".join("LAUDO PDF 4 GEMINI NOTEBOOK")      # letras espacadas, como nos logos antigos
    rascunho = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    larg_nome = sum(rascunho.textlength(t, font=f_nome) for t, _, _ in partes)
    larg_sub = rascunho.textlength(sub, font=f_sub)
    cel = Image.new("RGBA", (PASSO_X, PASSO_Y), (0, 0, 0, 0))
    d = ImageDraw.Draw(cel)
    x = (PASSO_X - larg_nome) / 2
    for texto, cor, opac in partes:
        d.text((x, 12), texto, font=f_nome, fill=cor + (round(255 * opac),))
        x += d.textlength(texto, font=f_nome)
    d.text(((PASSO_X - larg_sub) / 2, 46), sub, font=f_sub, fill=COR_SUB + (round(255 * OPACIDADE["sub"]),))
    return cel


def main():
    aqui = os.path.dirname(os.path.abspath(__file__))
    cel = marca()
    fundo = Image.new("RGBA", (LARGURA, ALTURA), COR_FUNDO + (255,))
    for linha, y in enumerate(range(0, ALTURA, PASSO_Y)):
        desloc = PASSO_X // 2 if linha % 2 else 0
        for x in range(-PASSO_X + desloc, LARGURA, PASSO_X):
            fundo.alpha_composite(cel, (x, y))
    destino = os.path.join(aqui, "fundo_laudo.png")
    fundo.convert("RGB").save(destino, optimize=True)
    print(f"Gerado {destino} ({os.path.getsize(destino) // 1024} KB)")


if __name__ == "__main__":
    main()
