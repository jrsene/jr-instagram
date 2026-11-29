"""Testes da verificação de trilha: ruído e tom puro são recusados; música real passa.
Rodar: python -m tests.trilha.test_trilha <arquivo_de_musica.mp3>  (precisa de numpy e ffmpeg)
Sem argumento, testa só os casos de ruído e tom puro."""
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from autopost import trilha  # noqa: E402


def _gravar(p: Path, x: np.ndarray):
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(trilha.SR)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())


def main():
    T = 40 * trilha.SR
    t = np.arange(T) / trilha.SR
    rng = np.random.default_rng(1)
    falhas = 0
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        _gravar(d / "seno.wav", 0.13 * np.sin(2 * np.pi * 220 * t) + 0.09 * np.sin(2 * np.pi * 330 * t))
        _gravar(d / "branco.wav", rng.normal(0, 0.1, T))
        marrom = np.cumsum(rng.normal(0, 1, T))
        _gravar(d / "marrom.wav", (marrom - marrom.mean()) / np.abs(marrom).max() * 0.5)
        casos = [("tom puro (220+330 Hz)", d / "seno.wav", False),
                 ("ruído branco", d / "branco.wav", False),
                 ("ruído marrom", d / "marrom.wav", False)]
        if len(sys.argv) > 1:
            casos.append((sys.argv[1], Path(sys.argv[1]), True))
        for nome, caminho, esperado in casos:
            ok, motivo = trilha.verificar(caminho, 10)
            resultado = "OK" if ok == esperado else "FALHOU"
            falhas += ok != esperado
            print(f"{resultado}: {nome} -> {ok} ({motivo})")
    sys.exit(1 if falhas else 0)


if __name__ == "__main__":
    main()
