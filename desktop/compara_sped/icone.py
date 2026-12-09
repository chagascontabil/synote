"""Gera o ícone do programa (synote.ico) só com a biblioteca padrão.

Mesmo desenho de ``synote/web/static/img/synote.svg``: quadrado arredondado
verde-petróleo com os traços brancos. Uso: ``python icone.py [destino.ico]``.
"""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

COR = (0x0F, 0x6B, 0x66)
TAMANHOS = (16, 20, 24, 32, 40, 48, 64, 128, 256)
# Desenho em uma grade de 24 x 24: segmentos de reta com traço de espessura 2 e pontas redondas
_TRACOS = (
    ((8.0, 7.5), (16.0, 7.5)),
    ((8.0, 12.0), (13.0, 12.0)),
    ((8.0, 16.5), (10.0, 18.5)),
    ((10.0, 18.5), (15.0, 13.5)),
)
_RAIO, _ESPESSURA = 6.0, 2.0


def _dist_segmento(x: float, y: float, a: tuple[float, float], b: tuple[float, float]) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = ((x - a[0]) * dx + (y - a[1]) * dy) / (dx * dx + dy * dy)
    t = 0.0 if t < 0 else 1.0 if t > 1 else t
    return ((x - a[0] - t * dx) ** 2 + (y - a[1] - t * dy) ** 2) ** 0.5


def _dist_quadrado(x: float, y: float) -> float:
    """Distância com sinal até a borda do quadrado arredondado (negativa por dentro)."""
    qx, qy = abs(x - 12.0) - (12.0 - _RAIO), abs(y - 12.0) - (12.0 - _RAIO)
    fora = (max(qx, 0.0) ** 2 + max(qy, 0.0) ** 2) ** 0.5
    return fora + min(max(qx, qy), 0.0) - _RAIO


def _cobertura(distancia: float, escala: float) -> float:
    return min(1.0, max(0.0, 0.5 - distancia * escala))


def desenhar(tamanho: int) -> list[list[tuple[int, int, int, int]]]:
    """Imagem RGBA (linhas de cima para baixo) com suavização de borda."""
    escala = tamanho / 24.0
    linhas = []
    for j in range(tamanho):
        linha = []
        y = (j + 0.5) / escala
        for i in range(tamanho):
            x = (i + 0.5) / escala
            alfa = _cobertura(_dist_quadrado(x, y), escala)
            branco = _cobertura(min(_dist_segmento(x, y, a, b) for a, b in _TRACOS) - _ESPESSURA / 2, escala)
            r, g, b = (round(c + (255 - c) * branco) for c in COR)
            linha.append((r, g, b, round(alfa * 255)))
        linhas.append(linha)
    return linhas


def _png(pixels: list[list[tuple[int, int, int, int]]]) -> bytes:
    def bloco(tipo: bytes, dados: bytes) -> bytes:
        return struct.pack(">I", len(dados)) + tipo + dados + struct.pack(">I", zlib.crc32(tipo + dados))

    tamanho = len(pixels)
    bruto = b"".join(b"\x00" + bytes(c for p in linha for c in p) for linha in pixels)
    return (b"\x89PNG\r\n\x1a\n" + bloco(b"IHDR", struct.pack(">IIBBBBB", tamanho, tamanho, 8, 6, 0, 0, 0))
            + bloco(b"IDAT", zlib.compress(bruto, 9)) + bloco(b"IEND", b""))


def _bmp(pixels: list[list[tuple[int, int, int, int]]]) -> bytes:
    """Imagem no formato de ícone clássico: BGRA de baixo para cima mais a máscara."""
    tamanho = len(pixels)
    cabecalho = struct.pack("<IiiHHIIiiII", 40, tamanho, tamanho * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    cores = b"".join(bytes((b, g, r, a)) for linha in reversed(pixels) for r, g, b, a in linha)
    mascara = bytes(((tamanho + 31) // 32) * 4) * tamanho
    return cabecalho + cores + mascara


def gerar_ico(destino: str | Path) -> Path:
    imagens = []
    for tamanho in TAMANHOS:
        pixels = desenhar(tamanho)
        imagens.append((tamanho, _png(pixels) if tamanho >= 256 else _bmp(pixels)))
    posicao = 6 + 16 * len(imagens)
    indice, corpo = b"", b""
    for tamanho, dados in imagens:
        indice += struct.pack("<BBBBHHII", tamanho % 256, tamanho % 256, 0, 0, 1, 32, len(dados), posicao)
        corpo += dados
        posicao += len(dados)
    destino = Path(destino)
    destino.write_bytes(struct.pack("<HHH", 0, 1, len(imagens)) + indice + corpo)
    return destino


if __name__ == "__main__":
    print(gerar_ico(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).with_name("synote.ico")))
