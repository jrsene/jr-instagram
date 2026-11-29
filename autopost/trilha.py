"""Trilha sonora dos reels: só música pronta (mp3 em assets/music), com verificação antes de usar.

Toda trilha passa por verificar(): se não for música (ruído, tom puro, mudo, estourado ou arquivo que não abre),
é recusada. Se nenhuma passar, o reel não sai. Nada é gerado por código.
"""
import subprocess
from pathlib import Path

import numpy as np

from . import library

SR = 22050
def _ler(caminho: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(caminho), "-vn", "-ac", "1", "-ar", str(SR),
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.int16).astype(np.float64) / 32768


def verificar(caminho: Path, minimo_s: float) -> tuple[bool, str]:
    """(ok, motivo). Recusa: arquivo que não abre, curto, mudo, estourado, ruído (sem picos de nota)
    e tom puro (energia concentrada em uma ou duas frequências)."""
    try:
        x = _ler(caminho)
    except Exception as e:
        return False, f"não abre ({type(e).__name__})"
    dur = len(x) / SR
    if dur < minimo_s:
        return False, f"curta ({dur:.0f} s, precisa de {minimo_s:.0f})"
    db = 20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-12)
    if db < -40 or db > -10:
        return False, f"volume fora da faixa ({db:.0f} dBFS)"
    if np.max(np.abs(x)) >= 0.999:
        return False, "estourado (clipagem)"
    N = 2048
    quadros = np.lib.stride_tricks.sliding_window_view(x, N)[::N // 2]
    S = np.abs(np.fft.rfft(quadros * np.hanning(N), axis=1)) ** 2
    f = np.fft.rfftfreq(N, 1 / SR)
    M = S[:, (f >= 80) & (f <= 4000)].mean(0)
    mediana = np.median(np.lib.stride_tricks.sliding_window_view(np.pad(M, 15, mode="edge"), 31), axis=1)
    picos = M > 3 * mediana  # notas: frequências que sobressaem do fundo
    # conta trechos contínuos de pico (cada nota ou harmônico forma um)
    trechos = int(np.sum(np.diff(np.concatenate([[0], picos.astype(int)])) == 1))
    if trechos < 8:
        return False, f"sem notas (ruído: só {trechos} picos de frequência)"
    if M.sum() > 0 and np.sort(M)[-3:].sum() / M.sum() > 0.5:
        return False, "tom puro (energia concentrada em poucas frequências)"
    return True, f"ok ({dur:.0f} s, {db:.0f} dBFS, {trechos} notas)"


def escolher(cfg: dict, log=print) -> Path | None:
    """Primeira trilha válida entre os mp3 de assets/music (em ordem). None = nenhuma serve.
    A trilha toca em loop (-stream_loop), então só precisa ser uma música de verdade, não ter a duração do reel."""
    pasta = library.ROOT / cfg.get("visual", {}).get("musica_pasta", "assets/music")
    candidatas = sorted(pasta.glob("*.mp3")) if pasta.exists() else []
    for c in candidatas:
        ok, motivo = verificar(c, 10)
        if ok:
            log(f"  trilha: {c.name} ({motivo})")
            return c
        log(f"  trilha {c.name} recusada: {motivo}")
    return None
