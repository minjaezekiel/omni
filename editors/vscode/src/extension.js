// Omni language support for VS Code.
//
// **Zero dependencies and no build step**, on purpose. Everything here
// uses the `vscode` API that ships with the editor and Node's own
// `child_process`, so the extension installs by copying this folder into
// `~/.vscode/extensions` — no `npm install`, no bundler, nothing to keep
// in step with a toolchain. That matters for a project whose stated goal
// is that end users should not face developer-level install complexity.
//
// **The compiler is the single source of truth.** Diagnostics come from
// `omni analyze --json` and the outline from `omni symbols`, both of
// which emit LSP-shaped JSON built from the real parser and type
// checker. Nothing here re-implements any part of the language: an
// extension that scanned the text with its own regexes would disagree
// with the compiler the first time the grammar changed, and would
// disagree silently.
//
// The syntax *highlighting* is the one exception, because TextMate
// grammars are how VS Code colours text before anything has run. It is
// therefore the only part of this extension that can drift, and
// `syntaxes/omni.tmLanguage.json` is written against the lexer's own
// keyword and escape tables for that reason.

const vscode = require("vscode");
const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

/** LSP severity (1 = Error, 2 = Warning) -> VS Code's enum. */
const SEVERITY = {
  1: vscode.DiagnosticSeverity.Error,
  2: vscode.DiagnosticSeverity.Warning,
};

let diagnostics;
let output;
let pending; // debounce timer
let warnedAboutExecutable = false;

function config() {
  return vscode.workspace.getConfiguration("omni");
}

/**
 * The `omni` command, with `${workspaceFolder}` expanded so a setting
 * can point into a project's own virtualenv — which is where it lives
 * during development (`interpreter/.venv/bin/omni`).
 */
function executable() {
  let configured = config().get("executablePath", "omni");
  const folder = vscode.workspace.workspaceFolders?.[0];
  if (folder) {
    configured = configured.replace(/\$\{workspaceFolder\}/g, folder.uri.fsPath);
  }
  return configured;
}

function run(args, onJson) {
  const command = executable();
  execFile(command, args, { timeout: 15000 }, (error, stdout, stderr) => {
    if (error && error.code === "ENOENT") {
      // Said once, not once per keystroke. An extension that reopens an
      // error popup on every edit is worse than one that is silent.
      if (!warnedAboutExecutable) {
        warnedAboutExecutable = true;
        vscode.window.showWarningMessage(
          `Omni: could not run '${command}'. Set "omni.executablePath" to the ` +
            `omni command (for example \${workspaceFolder}/interpreter/.venv/bin/omni).`
        );
      }
      return;
    }
    // A non-zero exit is normal: `omni analyze` always exits 0, but
    // `lint` and `check` exit 1 when they find something. What matters
    // is whether stdout parsed.
    if (!stdout) {
      if (stderr) output.appendLine(stderr.trim());
      return;
    }
    let parsed;
    try {
      parsed = JSON.parse(stdout);
    } catch (e) {
      output.appendLine(`could not parse output of 'omni ${args.join(" ")}': ${e}`);
      output.appendLine(stdout.slice(0, 2000));
      return;
    }
    onJson(parsed);
  });
}

/**
 * Analyses a document and publishes its diagnostics.
 *
 * **The unsaved buffer is analysed, not the file on disk.** Writing the
 * buffer to a temp file is what makes that possible, and it is the
 * difference between diagnostics that describe what you are typing and
 * diagnostics that describe what you last saved. The temp file keeps the
 * document's own extension and directory so that a relative `import`
 * still resolves — Omni resolves an import path relative to the
 * importing file, so analysing a copy in `/tmp` would report every
 * import as missing.
 */
function analyze(document) {
  if (document.languageId !== "omni") return;
  if (!config().get("diagnostics.enable", true)) {
    diagnostics.delete(document.uri);
    return;
  }

  const real = document.uri.fsPath;
  const useTemp = document.isDirty;
  let target = real;
  let cleanup = null;

  if (useTemp) {
    const directory = path.dirname(real);
    const base = path.basename(real, ".om");
    target = path.join(directory, `.${base}.omni-buffer.om`);
    try {
      fs.writeFileSync(target, document.getText());
      cleanup = () => fs.promises.unlink(target).catch(() => {});
    } catch (e) {
      // An unwritable directory is not a reason to show nothing: fall
      // back to the saved file, which is stale but real.
      target = real;
      cleanup = null;
    }
  }

  const includeLint = config().get("lint.enable", true);
  const args = includeLint ? ["analyze", target] : ["check", "--json", target];

  run(args, (payload) => {
    if (cleanup) cleanup();
    const entries = (payload.diagnostics || []).map((d) => {
      const range = new vscode.Range(
        d.range.start.line,
        d.range.start.character,
        d.range.end.line,
        d.range.end.character
      );
      const entry = new vscode.Diagnostic(
        range,
        d.message,
        SEVERITY[d.severity] ?? vscode.DiagnosticSeverity.Warning
      );
      entry.source = d.source || "omni";
      if (d.code) entry.code = d.code;
      if (d.relatedInformation) {
        entry.relatedInformation = d.relatedInformation
          .filter((info) => info.location && info.location.uri)
          .map(
            (info) =>
              new vscode.DiagnosticRelatedInformation(
                new vscode.Location(
                  document.uri,
                  new vscode.Range(
                    info.location.range.start.line,
                    info.location.range.start.character,
                    info.location.range.end.line,
                    info.location.range.end.character
                  )
                ),
                info.message
              )
          );
      }
      return entry;
    });
    diagnostics.set(document.uri, entries);
  });
  if (cleanup) {
    // Also removed if `run` never reaches its callback (a timeout, say),
    // so a crashed analysis cannot leave a stray file in the project.
    setTimeout(cleanup, 20000);
  }
}

function schedule(document) {
  const when = config().get("diagnostics.run", "onType");
  if (when === "onSave" && document.isDirty) return;
  clearTimeout(pending);
  pending = setTimeout(() => analyze(document), config().get("diagnostics.debounce", 300));
}

/**
 * The outline, go-to-symbol and breadcrumbs, from `omni symbols`.
 *
 * Asked for on every keystroke, so it has to answer on an unparseable
 * file: `omni symbols` prints `[]` rather than failing, and an empty
 * outline is the right answer for a file that does not parse — the
 * diagnostics say why.
 */
const symbolProvider = {
  provideDocumentSymbols(document) {
    return new Promise((resolve) => {
      run(["symbols", document.uri.fsPath], (list) => {
        resolve(toSymbols(list || [], document));
      });
      setTimeout(() => resolve([]), 5000);
    });
  },
};

const SYMBOL_KIND = {
  5: vscode.SymbolKind.Class,
  6: vscode.SymbolKind.Method,
  8: vscode.SymbolKind.Field,
  10: vscode.SymbolKind.Enum,
  11: vscode.SymbolKind.Interface,
  12: vscode.SymbolKind.Function,
  13: vscode.SymbolKind.Variable,
  14: vscode.SymbolKind.Constant,
  22: vscode.SymbolKind.EnumMember,
};

function toSymbols(list, document) {
  return list.map((item) => {
    const line = Math.max(item.line - 1, 0);
    const text = line < document.lineCount ? document.lineAt(line).text : "";
    const range = new vscode.Range(line, 0, line, Math.max(text.length, 1));
    const symbol = new vscode.DocumentSymbol(
      item.name,
      item.detail || "",
      SYMBOL_KIND[item.kind] ?? vscode.SymbolKind.Variable,
      range,
      range
    );
    if (item.children) symbol.children = toSymbols(item.children, document);
    return symbol;
  });
}

function runInTerminal(subcommand, extra) {
  const editor = vscode.window.activeTextEditor;
  if (!editor || editor.document.languageId !== "omni") {
    vscode.window.showInformationMessage("Omni: open a .om file first.");
    return;
  }
  editor.document.save().then(() => {
    const terminal =
      vscode.window.terminals.find((t) => t.name === "Omni") ||
      vscode.window.createTerminal("Omni");
    const file = editor.document.uri.fsPath;
    terminal.show(true);
    terminal.sendText(`${executable()} ${subcommand} "${file}"${extra || ""}`);
  });
}

/**
 * Format-on-save and `Format Document`, from `omni fmt --stdout`.
 *
 * The formatter's own answer, not this extension's: `omni fmt` is the
 * thing CI gates on, and a buffer formatted even slightly differently
 * here would be rejected by a check the author's editor said was fine.
 *
 * One edit spanning the whole document, because the formatter answers
 * with a whole file. A file that does not parse returns no edits at
 * all -- format-on-save fires mid-edit, and rewriting a buffer from a
 * half-parsed guess is how a formatter loses someone's work.
 */
const formattingProvider = {
  provideDocumentFormattingEdits(document) {
    return new Promise((resolve) => {
      execFile(
        executable(),
        ["fmt", "--stdout", document.uri.fsPath],
        { timeout: 15000 },
        (error, stdout, stderr) => {
          if (error || !stdout) {
            if (stderr) output.appendLine(stderr.trim());
            resolve([]);
            return;
          }
          if (stdout === document.getText()) {
            resolve([]);
            return;
          }
          const whole = new vscode.Range(
            document.positionAt(0),
            document.positionAt(document.getText().length)
          );
          resolve([vscode.TextEdit.replace(whole, stdout)]);
        }
      );
    });
  },
};

function activate(context) {
  diagnostics = vscode.languages.createDiagnosticCollection("omni");
  output = vscode.window.createOutputChannel("Omni");
  context.subscriptions.push(diagnostics, output);

  context.subscriptions.push(
    vscode.languages.registerDocumentSymbolProvider({ language: "omni" }, symbolProvider),
    vscode.languages.registerDocumentFormattingEditProvider(
      { language: "omni" },
      formattingProvider
    ),
    vscode.workspace.onDidOpenTextDocument(analyze),
    vscode.workspace.onDidSaveTextDocument(analyze),
    vscode.workspace.onDidChangeTextDocument((event) => schedule(event.document)),
    vscode.workspace.onDidCloseTextDocument((document) => diagnostics.delete(document.uri)),
    vscode.commands.registerCommand("omni.runFile", () => runInTerminal("run")),
    vscode.commands.registerCommand("omni.buildFile", () => {
      const editor = vscode.window.activeTextEditor;
      if (!editor) return;
      const out = editor.document.uri.fsPath.replace(/\.om$/, "");
      runInTerminal("build", ` -o "${out}" && "${out}"`);
    }),
    vscode.commands.registerCommand("omni.restartDiagnostics", () => {
      warnedAboutExecutable = false;
      vscode.workspace.textDocuments.forEach(analyze);
    })
  );

  vscode.workspace.textDocuments.forEach(analyze);
}

function deactivate() {
  clearTimeout(pending);
}

module.exports = { activate, deactivate };
