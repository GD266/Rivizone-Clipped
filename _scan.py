import re, sys, io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
s = open('web/index.html', encoding='utf-8').read()
# CSS includes both legacy and new before </style>
style = s[s.index('<style>')+7:s.index('</style>')]
js = s[s.index('<script>')+8:s.rindex('</script>')]
body = s[s.index('<body>'):s.index('<script src=')]
used = set()
for m in re.finditer(r'class="([^"]*)"', js + body):
    v = re.sub(r'\$\{[^}]*\}', ' ', m.group(1))
    for c in v.split():
        if re.match(r'^[A-Za-z_][\w-]*$', c):
            used.add(c)
for m in re.finditer(r'className\s*=\s*["\']([^"\']+)', js):
    used.update(m.group(1).split())
for m in re.finditer(r'classList\.(?:add|remove|toggle)\(\s*["\']([\w-]+)', js):
    used.add(m.group(1))
# also classList.add("a","b")
defined = set(re.findall(r'\.([A-Za-z_][\w-]*)', style))
missing = sorted(c for c in used if c not in defined)
print('USED', len(used), 'DEFINED', len(defined), 'MISSING', len(missing))
print('\n'.join(missing))
