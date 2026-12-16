"""Trusted gate: no application command runs before job assignment."""
import subprocess, sys
if __name__=='__main__':
    if sys.stdin.buffer.readline(16) != b'GO\n': raise SystemExit(125)
    raise SystemExit(subprocess.call(sys.argv[1:],stdin=subprocess.DEVNULL))
