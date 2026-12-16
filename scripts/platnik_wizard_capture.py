from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.integrations.platnik.gui_agent import main as agent_main


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    raise SystemExit(agent_main(['capture-walkthrough', *sys.argv[1:]]))
