"""What the images build from: every file non-test code embeds is copied by each Dockerfile that builds the Host and
let through by its ignore file, and none of them is a test's fixture."""
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent
RECIPES = {'deploy/yuki.Dockerfile': 'deploy/yuki.Dockerfile.dockerignore', 'deploy/core.Dockerfile': '.dockerignore'}
# A character, a string of either kind, a comment: a brace or a name inside one means nothing.
TOKEN = re.compile(r'//[^\n]*|/\*.*?\*/|b?r(#*)".*?"\1|b?"(?:\\.|[^"\\])*"'
                   r"|b?'(?:\\.[^']*|[^'\\])'", re.S)
EMBED = re.compile(r'\binclude(?:_str|_bytes)?!\s*[(\[{]\s*("(?:\\.|[^"\\])*")', re.S)
# Neither a plain path nor a file the build itself made, which build.rs names in a variable.
UNREAD = re.compile(r'\binclude_(?:str|bytes)!\s*[(\[{]\s*(?!\s|"|concat!\(\s*env!\()')
TEST = re.compile(r'#\[cfg\(test\)\]\s*(?:#\[[^\]]*\]\s*)*')


def blank(source):
    """The source with the inside of every string, character and comment blanked, each offset kept."""
    return TOKEN.sub(lambda found: re.sub(r'[^\n]', ' ', found.group()), source)


def item_end(code, start):
    """Where the item that begins at start ends: at its semicolon, or with the brace that closes its body."""
    depth = 0
    for at in range(start, len(code)):
        if code[at] in '([{':
            depth += 1
        elif code[at] in ')]}':
            depth -= 1
            if depth < 0:  # the last of a list, or of a struct's fields
                return at
            if depth == 0 and code[at] == '}':
                return at + 1
        elif code[at] == ';' and depth == 0:
            return at + 1
    return len(code)


def scan(root, entry):
    """Every (file, embedded path) of the crate whose root file is entry, outside its test items."""
    found, pending, seen = [], [Path(entry)], set()
    while pending:
        file = pending.pop()
        if file in seen:
            continue
        seen.add(file)
        source = (root / file).read_text(encoding='utf-8')
        code = blank(source)
        for match in reversed(list(TEST.finditer(code))):
            end = item_end(code, match.end())
            code = code[:match.start()] + re.sub(r'[^\n]', ' ', code[match.start():end]) + code[end:]
        for match in EMBED.finditer(source):
            if code[match.start():match.start() + 7] == 'include':
                path = json.loads(match.group(1))
                found.append((file.as_posix(), posixpath.normpath((PurePosixPath(file.as_posix()).parent / path).as_posix())))
        for match in UNREAD.finditer(source):
            if code[match.start():match.start() + 7] == 'include':
                raise AssertionError(f'{file}: a path this test cannot read')
        home = file.parent if file == Path(entry) or file.name == 'mod.rs' else file.with_suffix('')
        for match in re.finditer(r'\bmod\s+(\w+)\s*;', code):
            for module in (home / (match.group(1) + '.rs'), home / match.group(1) / 'mod.rs'):
                if (root / module).is_file():
                    pending.append(module)
                    break
            else:
                raise AssertionError(f'{file}: no file for module {match.group(1)}')
    return found


def copied(recipe, path):
    """Whether a COPY from the build's own folder brings the path to the same place, before the Host is built."""
    before = re.sub(r'\\\n', ' ', recipe).split('cargo build', 1)[0]
    for line in before.splitlines():
        words = line.split()
        if words[:1] != ['COPY'] or any(word.startswith('--from') for word in words):
            continue
        *sources, target = [word for word in words[1:] if not word.startswith('--')]
        for source in sources:
            source, place = source.rstrip('/'), target.rstrip('/')
            if path == source and posixpath.normpath(target + (path if target.endswith('/') else '')) == path:
                return True
            if path.startswith(source + '/') and posixpath.normpath(place) == posixpath.normpath(source):
                return True
    return False


def let_through(ignore, path):
    """Docker's rule: the last line that matches the path or a folder above it decides."""
    kept = True
    for line in ignore.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        rule = line.removeprefix('!').strip('/')
        pattern = re.escape(rule).replace(r'\*\*/', '(?:.*/)?').replace(r'\*\*', '.*').replace(r'\*', '[^/]*')
        if re.fullmatch(pattern + '(?:/.*)?', path):
            kept = line.startswith('!')
    return kept


class ImageEmbedsTests(unittest.TestCase):
    def embeds(self):
        found = scan(ROOT, 'src/main.rs')
        self.assertGreater(len(found), 10)
        return found

    def test_each_embedded_file_reaches_every_build(self):
        for recipe, ignore in RECIPES.items():
            recipe_text = (ROOT / recipe).read_text(encoding='utf-8')
            ignore_text = (ROOT / ignore).read_text(encoding='utf-8')
            for file, path in self.embeds():
                with self.subTest(recipe=recipe, file=file, path=path):
                    self.assertTrue((ROOT / path).is_file(), 'no such file')
                    self.assertTrue(copied(recipe_text, path), 'the Dockerfile does not copy it')
                    self.assertTrue(let_through(ignore_text, path), 'the ignore file keeps it out')

    def test_no_test_fixture_is_part_of_the_host(self):
        for file, path in self.embeds():
            with self.subTest(file=file):
                self.assertNotRegex(path, r'(^|/)(fixtures|tests|testdata)/')

    def test_the_hosts_copies_say_what_the_fixtures_say(self):
        def read(path):
            return json.loads((ROOT / path).read_text(encoding='utf-8'))
        contract, batch = read('src/memory/extract/contract.json'), read('fixtures/extract/v4-batch.json')
        self.assertEqual(contract, {name: batch[name] for name in ('instruction', 'schema')})
        self.assertEqual(read('src/model/profile_store/legacy/settings-defaults.json'),
                         read('tests/fixtures/import/model-v4/settings-defaults.json'))

    def test_the_rules_are_read_as_docker_reads_them(self):
        recipe = 'COPY a.toml b.rs ./\nCOPY kept/ kept/\nCOPY --from=x far/ far/\nCOPY one/f.json one/f.json\n' \
                 'RUN cargo build\nCOPY late/ late/\n'
        for path, expected in {'a.toml': True, 'kept/deep/x': True, 'far/x': False, 'one/f.json': True,
                               'one/g.json': False, 'late/x': False}.items():
            self.assertEqual(copied(recipe, path), expected, path)
        ignore = '*\n!kept/\n!kept/one/\n!kept/one/**\n**/._*\n'
        for path, expected in {'kept/one/x': True, 'other/x': False, 'kept/one/._x': False}.items():
            self.assertEqual(let_through(ignore, path), expected, path)
        code = 'fn a() { b("}"); }\n#[cfg(test)]\nmod t { fn x() { "{" ; } }\nfn c() {}'
        blanked = blank(code)
        start = TEST.search(blanked).end()
        self.assertEqual(code[item_end(blanked, start):], '\nfn c() {}')


if __name__ == '__main__':
    unittest.main()
