"""Sobe o Synote em modo demonstração: SEFAZ simulada e banco de dados separado.

Uso:  python scripts/demo.py [porta]

Nada daqui toca nos dados reais: o banco fica em %LOCALAPPDATA%/Synote/demo.
No primeiro acesso, abra http://127.0.0.1:8765 e cadastre o escritório.
"""

import os
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ))

base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "Synote" / "demo"
os.environ.setdefault("SYNOTE_DATA_DIR", str(base))
os.environ["SYNOTE_ENV"] = "dev"
os.environ["SYNOTE_SEFAZ_SIMULADO"] = "true"
os.environ["SYNOTE_DATABASE_URL"] = ""
os.environ.setdefault("SYNOTE_WORKER_INTERVALO_SEGUNDOS", "3")

if __name__ == "__main__":
    import uvicorn

    porta = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    os.environ.setdefault("SYNOTE_BASE_URL", f"http://127.0.0.1:{porta}")
    uvicorn.run("synote.web.app:app", host="127.0.0.1", port=porta, log_level="warning")
