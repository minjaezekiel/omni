# Omni for VS Code

Syntax highlighting, errors and warnings as you type, an outline, and
snippets for the [Omni](../../README.md) language.

## What it does

- **Highlighting** for `.om` — keywords, types, the standard library's
  functions, `${...}` string interpolation (highlighted as the
  expressions they are), the non-decimal number literals (`0xFF`,
  `0b1010_0110`), and Omni's own operators (`.?`, `??`, `..`).
- **Errors and warnings in the editor**, from the real compiler. Type
  errors, parse errors, and every `omni lint` finding — an unused
  binding, an unreachable statement, a shadowed name — each with the
  suggested fix attached.
- **Outline, breadcrumbs and go-to-symbol**, from the real parser: a
  method nested under its class, an enum's variants, a `let`
  distinguished from a `var`.
- **Snippets** for `def`, `class`, `trait`, `enum`, `match` on
  `Option`/`Result`, `compute(pure)` and the rest.
- **Run and build** from the editor title bar.

## Install

The extension needs the `omni` command. From the repository root:

```
cd interpreter && pip install -e .
```

Then copy or link this folder into your extensions directory:

```
ln -s "$PWD/editors/vscode" ~/.vscode/extensions/omni-lang
```

Reload VS Code. **There is nothing to build** — no `npm install`, no
bundler. If `omni` is not on your `PATH`, set it in Settings:

```json
"omni.executablePath": "${workspaceFolder}/interpreter/.venv/bin/omni"
```

## Settings

| Setting | Default | What it does |
|---|---|---|
| `omni.executablePath` | `omni` | The `omni` command. `${workspaceFolder}` is expanded. |
| `omni.diagnostics.enable` | `true` | Show errors and warnings. |
| `omni.diagnostics.run` | `onType` | `onType` (debounced, analyses the unsaved buffer) or `onSave`. |
| `omni.diagnostics.debounce` | `300` | Milliseconds after the last keystroke. |
| `omni.lint.enable` | `true` | Include lint warnings, not just errors. |

## How it works, and why it is built this way

**The compiler is the single source of truth.** Diagnostics come from
`omni analyze`, which emits LSP-shaped JSON built by the real parser and
type checker, and the outline comes from `omni symbols`. Nothing here
re-implements any part of the language. An extension that scanned the
text with its own regexes would disagree with the compiler the first
time the grammar changed — and would disagree *silently*, which is
worse.

Syntax highlighting is the one exception, because TextMate grammars are
how VS Code colours text before anything has run. It is therefore the
only part that can drift, and
`interpreter/tests/test_ide.py` checks the grammar against the lexer's
own keyword and escape tables so that a new keyword cannot quietly start
rendering as a plain identifier.

**Zero dependencies and no build step**, so the extension installs by
copying a folder. That is deliberate: a toolchain the user has to
maintain to read their own code is the kind of friction this project
exists to avoid.

**Your unsaved buffer is what gets analysed.** It is written to a
hidden sibling file (`.name.omni-buffer.om`) rather than to `/tmp`,
because Omni resolves an `import` relative to the importing file — a
copy somewhere else would report every import as missing. The file is
removed as soon as the analysis returns.

Formatting is wired: `Format Document` and format-on-save call
`omni fmt --stdout`, so the buffer gets the formatter's own answer and
never a second opinion that CI would reject. A file that does not
parse returns no edits — format-on-save fires mid-edit, and rewriting
a buffer from a half-parsed guess is how a formatter loses work.

## There is a language server too

`omni lsp` speaks LSP on stdin/stdout: diagnostics against the unsaved
buffer, document symbols, hover, go-to-definition and formatting. Any
LSP-capable editor can use it today —

```lua
-- Neovim
vim.lsp.start({ name = "omni", cmd = { "omni", "lsp" },
                root_dir = vim.fs.dirname(vim.fs.find({ "omni.toml", ".git" }, { upward = true })[1]) })
```

```toml
# Helix, languages.toml
[[language]]
name = "omni"
file-types = ["om"]
language-servers = ["omni"]

[language-server.omni]
command = "omni"
args = ["lsp"]
```

**This extension does not use it yet.** It shells out to `omni
analyze` and `omni symbols` per change, which pays a Python startup on
every keystroke and can only see the file on disk. Switching to the
server needs `vscode-languageclient`, and with it an npm dependency
and a build step for an extension that currently has neither — so it
is a deliberate follow-up rather than an oversight.

## Not yet

Completion, rename and find-references. Hover and go-to-definition
resolve by *name* against the open document rather than by scope, so a
local shadowing a top-level function points at the function. Scope-aware
resolution is what all of these want, so it is one piece of work.
