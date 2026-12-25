"""Tratamentos de foto para stories e posts (pedido do Junior em 23/12/2026).

lapis: a foto vira esboço a lápis sobre papel (mesma ideia do post da Poliana).
Usado só quando visual.foto_estilo = lapis; o padrão é a foto inteira, sem tratamento.
"""
import numpy as np
from PIL import Image, ImageChops, ImageFilter, ImageOps

PAPEL = (244, 239, 232)  # #F4EFE8, o mesmo creme das montagens


def lapis(im: Image.Image, detalhe: int = 14) -> Image.Image:
    """Esboço a lápis: dodge de cor da foto em cinza com o negativo borrado."""
    g = ImageOps.grayscale(im)
    borrado = ImageOps.invert(g).filter(ImageFilter.GaussianBlur(detalhe))
    a = np.asarray(g, dtype=np.float32)
    b = np.asarray(borrado, dtype=np.float32)
    esboco = np.clip(a * 255.0 / np.maximum(255.0 - b, 1.0), 0, 255).astype(np.uint8)
    papel = Image.new("RGB", im.size, PAPEL)
    return ImageChops.multiply(Image.fromarray(esboco).convert("RGB"), papel)
