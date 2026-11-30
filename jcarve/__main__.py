"""`python -m jcarve` -- the same CLI as the `jcarve` command."""
from jcarve.carve import main

if __name__ == '__main__':      # guarded: multiprocessing re-imports __main__
    main()
