from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.integrations.platnik.gui_agent import main as agent_main


if __name__ == '__main__':
    raise SystemExit(agent_main(['capture-walkthrough', *sys.argv[1:]]))
