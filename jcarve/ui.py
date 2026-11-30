"""`jcarve-ui` -- launch the Streamlit front end.

app.py is a Streamlit script, not an importable module (importing it would
draw the page), so this only points `streamlit run` at it.
"""
import sys
from pathlib import Path


def main():
    try:
        from streamlit.web import cli
    except ImportError:
        sys.exit('the UI needs Streamlit:  pip install "jcarve[ui]"')
    sys.argv = ['streamlit', 'run', str(Path(__file__).with_name('app.py')), *sys.argv[1:]]
    sys.exit(cli.main())


if __name__ == '__main__':
    main()
