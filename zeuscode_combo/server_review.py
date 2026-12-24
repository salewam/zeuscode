"""Read only the two registered API modules; never return source text."""
import json
import re
import subprocess
import sys

SSH = ['/usr/bin/ssh', '-F', '/dev/null', '-T', '-B', 'en0', '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no', '-o', 'ConnectTimeout=8', '-i', '/Users/money/Desktop/ssh-captcha-deploy/id_captcha_deploy', 'vitaly@187.13.75.189']
PROBE = "import ast, json, os, stat, resource\nresource.setrlimit(resource.RLIMIT_CPU, (6, 6))\nresource.setrlimit(resource.RLIMIT_AS, (256 << 20, 256 << 20))\nd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)\nfor name in ('opt','quicon','api','app'):\n    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=d)\n    os.close(d)\n    d = child\nout = []\nlinks = []\nfor name in ('main.py', 'console_gateway.py'):\n    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=d),'rb') as f:\n        st = os.fstat(f.fileno())\n        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 2097152:\n            raise ValueError()\n        data = f.read(2097153)\n        if len(data) != st.st_size:\n            raise ValueError()\n    tree = ast.parse(data.decode('utf-8-sig'))\n    functions = [n for n in ast.walk(tree) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))]\n    routes = [n for n in functions if any(isinstance(dec,ast.Call) and isinstance(dec.func,ast.Attribute) and dec.func.attr in ('get','post','put','patch','delete','websocket') for dec in n.decorator_list)]\n    out.extend([len(functions),len(routes),min((n.lineno for n in routes),default=0)])\n    peer = 'console_gateway' if name == 'main.py' else 'main'\n    def matches(node):\n        if isinstance(node, ast.Import):\n            return any(a.name in (peer, 'app.' + peer) for a in node.names)\n        if isinstance(node, ast.ImportFrom):\n            if node.level > 1:\n                return False\n            return node.module == peer or (not node.level and node.module == 'app.' + peer) or (\n                ((node.level and not node.module) or (not node.level and node.module == 'app'))\n                and any(a.name == peer for a in node.names))\n        return False\n    links.append(min((n.lineno for n in ast.walk(tree) if matches(n)), default=0))\nout.extend(links)\nprint(json.dumps(out))\n"


def main():
    if len(sys.argv) != 2 or not re.fullmatch('[a-f0-9]{32}', sys.argv[1]):
        raise SystemExit(2)
    result = []
    try:
        p = subprocess.run([*SSH, '/usr/bin/python3 -ISB -'], input=PROBE.encode(),
                           capture_output=True, timeout=20, check=True)
        values = json.loads(p.stdout)
        if isinstance(values, list) and len(values) == 8 and all(type(v) is int and 0 <= v <= 2097152 for v in values):
            result = values
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    print(f'ZSERVER:{sys.argv[1]}:{json.dumps(result)}:END')


if __name__ == '__main__':
    main()
