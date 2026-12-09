// Read Claude Code's own feature definitions out of the installed binary.
//
//   node claude_features.mjs <binary>  < rules.json   →  {"features": {…}, "failed": {…}}
//
// Host-only; the sync step (sync-claude-features.sh via claude_code_requests.extract)
// is the one caller, and the container never runs it. See claude_code_requests.py
// for why the definitions are read out of the client at all.
//
// ══ Why a parser, not byte patterns ══
// Regexes over a minified bundle are fragile whenever the build layout changes:
// helper extraction, identifier renames, and code-split chunking preserve the
// semantic definitions while shifting surrounding bytes. Parsing with acorn and
// eslint-scope (both vendored, see vendor/VENDOR.md) and folding constants across
// declared chunk imports stays stable across minifier and bundler shifts.
//
// What still needs review is a feature that was removed (its anchor is nowhere:
// ABSENT, reported once by the sync) or rebuilt structurally. That is inherent to
// static inspection without executing the target binary.
//
// ══ Modules ══
// A chunk opens with Bun's `// @bun` banner and its source ends at a NUL. A blob
// with no banner at all (the fixtures) is one module. Regions that do not parse are
// Bun's own runtime pieces, not the client's code.
import { readFileSync } from "node:fs";
import * as acorn from "./acorn.mjs";
import { analyze } from "./eslint-scope.mjs";

const ABSENT = "anchor_absent_from_build";
const BANNER = Buffer.from("// @bun");
const PARSE = { ecmaVersion: "latest", sourceType: "module", ranges: true };
// eslint-scope's visitor keys predate a few node types (class static blocks);
// walk those by their child nodes instead of skipping them.
const SCOPE = {
  ecmaVersion: 2025, sourceType: "module",
  fallback: (node) => Object.keys(node).filter((k) => !SKIP.has(k) && node[k] && typeof node[k] === "object"),
};
const SKIP = new Set(["type", "start", "end", "range", "loc", "parent"]);
const DYN = Symbol("dynamic");
const TAG = /^\s*<([A-Za-z][\w-]{0,30})>$/;
const MAX_FOLD = 8;
const MAX_BRANCHES = 64;
const BRAND_CI = /\b(?:claude|anthropic)\b/i;
const BRAND_CS = /\b(?:Claude|Anthropic)\b/;

class Fail extends Error {}

// ── walking ─────────────────────────────────────────────────────────────

function children(node) {
  const out = [];
  for (const key of Object.keys(node)) {
    if (SKIP.has(key)) continue;
    const value = node[key];
    if (Array.isArray(value)) { for (const c of value) if (c && typeof c.type === "string") out.push(c); }
    else if (value && typeof value.type === "string") out.push(value);
  }
  return out;
}

function walk(node, visit, parent = null) {
  visit(node, parent);
  for (const child of children(node)) walk(child, visit, node);
}

const FUNCTION = new Set(["FunctionDeclaration", "FunctionExpression", "ArrowFunctionExpression"]);

// The same walk, but not into nested functions: what a function or an object
// literal says itself, not what closures inside it say.
function walkShallow(node, visit) {
  visit(node);
  for (const child of children(node)) if (!FUNCTION.has(child.type)) walkShallow(child, visit);
}

function stringValue(node) {
  if (!node) return null;
  if (node.type === "Literal" && typeof node.value === "string") return node.value;
  if (node.type === "TemplateLiteral" && node.expressions.length === 0) return node.quasis[0].value.cooked;
  return null;
}

function keyName(property) {
  if (property.computed) return null;
  if (property.key.type === "Identifier") return property.key.name;
  return typeof property.key.value === "string" ? property.key.value : null;
}

function objectProps(node) {
  if (node?.type !== "ObjectExpression") return new Map();
  const out = new Map();
  for (const p of node.properties) {
    if (p.type !== "Property" || p.computed) continue;
    const k = keyName(p);
    if (k !== null) out.set(k, p);
  }
  return out;
}

function isTruthyLiteral(node) {
  if (!node) return false;
  if (node.type === "Literal") return node.value === true;
  return node.type === "UnaryExpression" && node.operator === "!" && node.argument?.type === "Literal" && node.argument.value === 0;
}

function isNullishNode(node) {
  if (!node) return true;
  if (node.type === "Literal") return node.value === null;
  if (node.type === "Identifier") return node.name === "undefined";
  return node.type === "UnaryExpression" && node.operator === "void";
}

function commonPrefix(strings) {
  if (!strings.length) return "";
  let prefix = strings[0];
  for (let i = 1; i < strings.length; i++) {
    const s = strings[i];
    let j = 0;
    const limit = Math.min(prefix.length, s.length);
    while (j < limit && prefix.charCodeAt(j) === s.charCodeAt(j)) j++;
    prefix = prefix.slice(0, j);
    if (!prefix) break;
  }
  return prefix;
}

function firstSentence(text) {
  if (typeof text !== "string") return null;
  const line = text.trimStart().split(/\r?\n/, 1)[0].trim();
  if (!line) return null;
  const m = /^([^\r\n]+?\.)(?=\s|$)/.exec(line);
  return m ? m[1].trim() : null;
}

function dedupePush(list, seen, value) {
  if (typeof value !== "string") return;
  const trimmed = value.trim();
  if (!trimmed || seen.has(trimmed)) return;
  seen.add(trimmed);
  list.push(trimmed);
}

function enclosingFunction(module, node) {
  let owner = null;
  walk(module.ast, (n) => {
    if (FUNCTION.has(n.type) && n.start <= node.start && n.end >= node.end
        && (!owner || n.end - n.start < owner.end - owner.start)) owner = n;
  });
  return owner;
}

// ── the binary as modules ───────────────────────────────────────────────

class Module {
  constructor(data, id, start, end) {
    this.id = id;
    this.source = data.toString("utf8", start, end);
    this._ast = undefined;
    this._scope = undefined;
  }

  get ast() {
    if (this._ast === undefined) {
      try { this._ast = acorn.parse(this.source, PARSE); } catch { this._ast = null; }
    }
    return this._ast;
  }

  forget() { if (!this.keep) { this._ast = undefined; this._scope = undefined; } }

  // Which declaration each name refers to, and the module's declarations as units.
  get scope() {
    if (this._scope === undefined) this._scope = new ModuleScope(this);
    return this._scope;
  }
}

function modules(data) {
  const out = [];
  let at = data.indexOf(BANNER);
  if (at === -1) return [new Module(data, 0, 0, data.length)];
  while (at !== -1) {
    let end = data.indexOf(0, at);
    if (end === -1) end = data.length;
    out.push(new Module(data, at, at, end));
    at = data.indexOf(BANNER, end);
  }
  return out;
}

// A module's top-level declarations are the units the prompt rule measures
// distance over: a function, one declarator, one import binding, or any other
// top-level statement (an anchor can sit in a bare expression statement).
// A chunk's closing `export{…}` names every binding it shares; as a unit it would
// put all of them two steps from each other, so export lists are not units.
class ModuleScope {
  constructor(module) {
    this.module = module;
    const manager = analyze(module.ast, SCOPE);
    this.top = manager.globalScope.childScopes.find((s) => s.type === "module") || manager.globalScope;
    this.resolved = new Map();
    for (const scope of manager.scopes) for (const ref of scope.references) this.resolved.set(ref.identifier, ref.resolved);
    this.units = [];
    for (const statement of module.ast.body) {
      if (statement.type === "ExportAllDeclaration") continue;
      if (statement.type === "ExportNamedDeclaration" && !statement.declaration) continue;
      const decl = statement.type === "ExportNamedDeclaration" ? statement.declaration : statement;
      if (decl.type === "VariableDeclaration") for (const d of decl.declarations) this.units.push({ node: d, vars: [] });
      else if (decl.type === "ImportDeclaration") for (const s of decl.specifiers) this.units.push({ node: s, vars: [] });
      else this.units.push({ node: decl, vars: [] });
    }
    this.units.sort((a, b) => a.node.start - b.node.start);
    for (const variable of this.top.variables) {
      for (const def of variable.defs) {
        const unit = this.unitAt(def.name.start);
        if (unit && !unit.vars.includes(variable)) unit.vars.push(variable);
      }
    }
    this.edges = new Map(this.units.map((u) => [u, new Set()]));
    for (const variable of this.top.variables) {
      const homes = new Set(variable.defs.map((d) => this.unitAt(d.name.start)).filter(Boolean));
      for (const ref of variable.references) {
        const from = this.unitAt(ref.identifier.start);
        if (!from) continue;
        for (const home of homes) {
          if (home === from) continue;
          this.edges.get(from).add(home);
          this.edges.get(home).add(from);
        }
      }
    }
  }

  unitAt(pos) {
    let lo = 0, hi = this.units.length - 1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1, node = this.units[mid].node;
      if (pos < node.start) hi = mid - 1;
      else if (pos >= node.end) lo = mid + 1;
      else return this.units[mid];
    }
    return null;
  }

  variable(name) { return this.top.set.get(name) || null; }
}

// ── the program: modules, exports, constant folding ─────────────────────

class Program {
  constructor(data) {
    this.modules = modules(data);
    this.exports = new Map();          // exported name → [{module, local}]
    this.unparseable = [];
  }

  // One pass over every module: record what it exports, and hand the AST to
  // `visit` while it is in memory. Only modules that `visit` marks keep theirs.
  scan(visit) {
    for (const module of this.modules) {
      const ast = module.ast;
      if (!ast) { this.unparseable.push(module); continue; }
      for (const statement of ast.body) {
        if (statement.type !== "ExportNamedDeclaration") continue;
        if (statement.source) continue;           // re-exports from elsewhere: not a definition here
        for (const spec of statement.specifiers || []) {
          const exported = spec.exported.name ?? spec.exported.value;
          (this.exports.get(exported) || this.exports.set(exported, []).get(exported))
            .push({ module, local: spec.local.name });
        }
        if (statement.declaration) {
          const d = statement.declaration;
          const names = d.type === "VariableDeclaration" ? d.declarations.map((x) => x.id.name) : [d.id?.name];
          for (const name of names.filter(Boolean)) {
            (this.exports.get(name) || this.exports.set(name, []).get(name)).push({ module, local: name });
          }
        }
      }
      visit(module, ast);
      module.forget();
    }
  }

  // The string an expression always evaluates to, or null. Literals, templates,
  // `+`, and names bound to a constant: a declaration initialised once and never
  // written again, or an import of one. Which declaration a name means is the
  // scope analyser's answer, so a same-named local elsewhere never stands in; a
  // parameter or an undeclared name is dynamic.
  evaluate(module, node, depth = 0) {
    if (!node || depth > MAX_FOLD) return null;
    switch (node.type) {
      case "Literal": return typeof node.value === "string" ? node.value : null;
      case "TemplateLiteral": {
        const parts = this.render(module, node, depth);
        return parts.includes(DYN) ? null : parts.join("");
      }
      case "BinaryExpression": {
        if (node.operator !== "+") return null;
        const left = this.evaluate(module, node.left, depth + 1);
        const right = left === null ? null : this.evaluate(module, node.right, depth + 1);
        return right === null ? null : left + right;
      }
      case "Identifier": {
        const variable = module.scope.resolved.get(node);
        return variable ? this.valueOf(module, variable, depth + 1) : null;
      }
      default: return null;
    }
  }

  // A template as runs of static text, with DYN where an interpolation is not
  // constant. Adjacent static pieces are joined: `</${T}>` is one run "</event>".
  render(module, template, depth = 0) {
    const out = [];
    const push = (piece) => {
      if (piece !== DYN && typeof out[out.length - 1] === "string") out[out.length - 1] += piece;
      else out.push(piece);
    };
    template.quasis.forEach((quasi, i) => {
      push(quasi.value.cooked ?? DYN);
      if (i < template.expressions.length) {
        const value = this.evaluate(module, template.expressions[i], depth + 1);
        push(value === null ? DYN : value);
      }
    });
    return out;
  }

  valueOf(module, variable, depth) {
    if (variable.defs.length !== 1 || depth > MAX_FOLD) return null;
    const def = variable.defs[0];
    if (def.type === "Variable") {
      // Written anywhere but its own initialiser: not a constant.
      if (variable.references.some((r) => r.isWrite() && !r.init)) return null;
      return this.evaluate(module, def.node.init, depth + 1);
    }
    if (def.type === "ImportBinding" && def.node.type === "ImportSpecifier") {
      return this.exported(def.node.imported.name ?? def.node.imported.value, depth + 1);
    }
    return null;
  }

  // The importing chunk names its source by a path only Bun's module graph
  // resolves, so every chunk that exports the name is asked. One that exports
  // something other than a constant answers null; two different constants are no
  // answer. (In 2.1.285 no imported name has more than one exporter.)
  exported(name, depth) {
    const values = new Set();
    for (const { module, local } of this.exports.get(name) || []) {
      if (!module.ast) continue;
      const variable = module.scope.variable(local);
      const value = variable ? this.valueOf(module, variable, depth) : null;
      if (value !== null) values.add(value);
    }
    return values.size === 1 ? [...values][0] : null;
  }

  // The function a callee name refers to, followed through an import if need be.
  functionOf(module, identifier, depth = 0) {
    const variable = module.scope.resolved.get(identifier);
    if (!variable) return null;
    return this.functionOfVariable(module, variable, depth);
  }

  functionOfVariable(module, variable, depth) {
    if (variable.defs.length !== 1 || depth > MAX_FOLD) return null;
    const def = variable.defs[0];
    if (def.type === "FunctionName") return { module, fn: def.node };
    if (def.type === "Variable" && def.node.init && FUNCTION.has(def.node.init.type)) return { module, fn: def.node.init };
    if (def.type === "ImportBinding" && def.node.type === "ImportSpecifier") {
      const name = def.node.imported.name ?? def.node.imported.value;
      const found = [];
      for (const { module: m, local } of this.exports.get(name) || []) {
        if (!m.ast) continue;
        const v = m.scope.variable(local);
        const f = v && this.functionOfVariable(m, v, depth + 1);
        if (f) found.push(f);
      }
      return found.length === 1 ? found[0] : null;
    }
    return null;
  }

  // Static leading text of an expression before the first unresolvable dynamic
  // interpolation. Follows local constants, cross-chunk imports, `+`, templates,
  // optional local branch bindings (`env`), and direct function calls.
  leadingText(module, node, depth = 0, env = null) {
    if (!node || depth > MAX_FOLD) return null;
    switch (node.type) {
      case "Literal":
        return typeof node.value === "string" ? { text: node.value, complete: true } : null;
      case "TemplateLiteral": {
        let acc = "";
        for (let i = 0; i < node.quasis.length; i++) {
          const cooked = node.quasis[i].value.cooked;
          if (cooked === null || cooked === undefined) return acc ? { text: acc, complete: false } : null;
          acc += cooked;
          if (i < node.expressions.length) {
            const sub = this.leadingText(module, node.expressions[i], depth + 1, env);
            if (!sub) return acc ? { text: acc, complete: false } : null;
            acc += sub.text;
            if (!sub.complete) return { text: acc, complete: false };
          }
        }
        return { text: acc, complete: true };
      }
      case "BinaryExpression": {
        if (node.operator !== "+") return null;
        const left = this.leadingText(module, node.left, depth + 1, env);
        if (!left) return null;
        if (!left.complete) return left;
        const right = this.leadingText(module, node.right, depth + 1, env);
        if (!right) return { text: left.text, complete: false };
        return { text: left.text + right.text, complete: right.complete };
      }
      case "Identifier": {
        const variable = module.scope.resolved.get(node);
        if (!variable) return null;
        if (env && env.has(variable)) return { text: env.get(variable), complete: true };
        return this.leadingOfVariable(module, variable, depth + 1, env);
      }
      case "CallExpression": {
        if (node.callee.type !== "Identifier") return null;
        const target = this.functionOf(module, node.callee, depth + 1);
        return target ? this.fnLeadingText(target.module, target.fn, depth + 1) : null;
      }
      default:
        return null;
    }
  }

  leadingOfVariable(module, variable, depth, env = null) {
    if (variable.defs.length !== 1 || depth > MAX_FOLD) return null;
    const def = variable.defs[0];
    if (def.type === "Variable") {
      if (variable.references.some((r) => r.isWrite() && !r.init)) return null;
      return this.leadingText(module, def.node.init, depth + 1, env);
    }
    if (def.type === "ImportBinding" && def.node.type === "ImportSpecifier") {
      const name = def.node.imported.name ?? def.node.imported.value;
      const results = [];
      for (const { module: m, local } of this.exports.get(name) || []) {
        if (!m.ast) continue;
        const v = m.scope.variable(local);
        const r = v ? this.leadingOfVariable(m, v, depth + 1) : null;
        if (r) results.push(r);
      }
      if (!results.length) return null;
      const uniq = new Set(results.map((r) => r.text));
      return uniq.size === 1 ? results[0] : null;
    }
    return null;
  }

  fnLeadingText(module, fn, depth = 0, env = null) {
    if (!fn || !fn.body || depth > MAX_FOLD) return null;
    if (fn.body.type !== "BlockStatement") return this.leadingText(module, fn.body, depth + 1, env);
    const results = [];
    walkShallow(fn.body, (n) => {
      if (n.type !== "ReturnStatement" || !n.argument) return;
      const r = this.leadingText(module, n.argument, depth + 1, env);
      if (r && r.text) results.push(r);
    });
    if (!results.length) return null;
    const prefix = commonPrefix(results.map((r) => r.text));
    if (!prefix) return null;
    const complete = results.every((r) => r.complete && r.text === prefix);
    return { text: prefix, complete };
  }

  // Static trailing text after the last dynamic slot (used for wrapper trailers).
  trailingText(module, node, depth = 0) {
    if (!node || depth > MAX_FOLD) return null;
    switch (node.type) {
      case "Literal":
        return typeof node.value === "string" ? { text: node.value, complete: true } : null;
      case "TemplateLiteral": {
        let acc = "";
        for (let i = node.quasis.length - 1; i >= 0; i--) {
          const cooked = node.quasis[i].value.cooked;
          if (cooked === null || cooked === undefined) return acc ? { text: acc, complete: false } : null;
          acc = cooked + acc;
          if (i > 0) {
            const sub = this.trailingText(module, node.expressions[i - 1], depth + 1);
            if (!sub) return acc ? { text: acc, complete: false } : null;
            acc = sub.text + acc;
            if (!sub.complete) return { text: acc, complete: false };
          }
        }
        return { text: acc, complete: true };
      }
      case "BinaryExpression": {
        if (node.operator !== "+") return null;
        const right = this.trailingText(module, node.right, depth + 1);
        if (!right) return null;
        if (!right.complete) return right;
        const left = this.trailingText(module, node.left, depth + 1);
        if (!left) return { text: right.text, complete: false };
        return { text: left.text + right.text, complete: left.complete };
      }
      case "Identifier": {
        const variable = module.scope.resolved.get(node);
        if (!variable) return null;
        const val = this.valueOf(module, variable, depth + 1);
        if (val !== null) return { text: val, complete: true };
        if (variable.defs.length === 1 && variable.defs[0].type === "Variable"
            && !variable.references.some((r) => r.isWrite() && !r.init)) {
          return this.trailingText(module, variable.defs[0].node.init, depth + 1);
        }
        return null;
      }
      case "CallExpression": {
        if (node.callee.type !== "Identifier") return null;
        const target = this.functionOf(module, node.callee, depth + 1);
        return target ? this.fnTrailingText(target.module, target.fn, depth + 1) : null;
      }
      default:
        return null;
    }
  }

  fnTrailingText(module, fn, depth = 0) {
    if (!fn || !fn.body || depth > MAX_FOLD) return null;
    if (fn.body.type !== "BlockStatement") return this.trailingText(module, fn.body, depth + 1);
    const returns = [];
    walkShallow(fn.body, (n) => { if (n.type === "ReturnStatement" && n.argument) returns.push(n.argument); });
    if (returns.length !== 1) return null;
    return this.trailingText(module, returns[0], depth + 1);
  }

  // All constant string values an expression can evaluate to across ternary branches.
  possibleValues(module, node, depth = 0, env = null) {
    if (!node || depth > MAX_FOLD) return [];
    const exact = env ? null : this.evaluate(module, node, depth);
    if (exact !== null) return [exact];
    switch (node.type) {
      case "Literal":
        return typeof node.value === "string" ? [node.value] : [];
      case "ConditionalExpression": {
        const a = this.possibleValues(module, node.consequent, depth + 1, env);
        const b = this.possibleValues(module, node.alternate, depth + 1, env);
        return [...new Set([...a, ...b])].slice(0, MAX_BRANCHES);
      }
      case "TemplateLiteral": {
        let acc = [""];
        for (let i = 0; i < node.quasis.length; i++) {
          const cooked = node.quasis[i].value.cooked;
          if (cooked === null || cooked === undefined) return [];
          acc = acc.map((s) => s + cooked);
          if (i < node.expressions.length) {
            const vals = this.possibleValues(module, node.expressions[i], depth + 1, env);
            if (!vals.length) return [];
            const next = [];
            for (const left of acc) {
              for (const right of vals) {
                next.push(left + right);
                if (next.length >= MAX_BRANCHES) break;
              }
              if (next.length >= MAX_BRANCHES) break;
            }
            acc = next;
          }
        }
        return [...new Set(acc)];
      }
      case "BinaryExpression": {
        if (node.operator !== "+") return [];
        const lefts = this.possibleValues(module, node.left, depth + 1, env);
        const rights = this.possibleValues(module, node.right, depth + 1, env);
        if (!lefts.length || !rights.length) return [];
        const out = [];
        for (const l of lefts) for (const r of rights) {
          out.push(l + r);
          if (out.length >= MAX_BRANCHES) return [...new Set(out)];
        }
        return [...new Set(out)];
      }
      case "Identifier": {
        const variable = module.scope.resolved.get(node);
        if (!variable) return [];
        if (env && env.has(variable)) return [env.get(variable)];
        if (variable.defs.length !== 1) return [];
        const def = variable.defs[0];
        if (def.type === "Variable" && !variable.references.some((r) => r.isWrite() && !r.init)) {
          return this.possibleValues(module, def.node.init, depth + 1, env);
        }
        const val = this.valueOf(module, variable, depth + 1);
        return val !== null ? [val] : [];
      }
      default:
        return [];
    }
  }
}

// The one template a function returns (expression body, or a single return).
function returnedTemplate(fn) {
  if (fn.body.type === "TemplateLiteral") return fn.body;
  if (fn.body.type !== "BlockStatement") return null;
  const returns = [];
  walkShallow(fn.body, (n) => { if (n.type === "ReturnStatement") returns.push(n); });
  return returns.length === 1 && returns[0].argument?.type === "TemplateLiteral" ? returns[0].argument : null;
}

function head(parts) {
  const at = parts.indexOf(DYN);
  return { text: (at === -1 ? parts : parts.slice(0, at)).join(""), dynamic: at !== -1, rest: at === -1 ? [] : parts.slice(at) };
}

// ── anchors ─────────────────────────────────────────────────────────────

// The rule tables keep the anchors in the notation they were always written in;
// what they mean is structural. `key:"value"` is an object property with that key
// and that string value (any quoting, any spacing); `case"a":return"b"` is a switch
// case on "a" whose body returns "b".
function anchorOf(text) {
  if (text.includes("|")) {
    const rawParts = text.split("|");
    const parts = rawParts.map((part) => {
      const a = anchorOf(part);
      return a && !a.parts ? { tag: part, ...a } : null;
    });
    if (parts.some((p) => !p)) return null;
    return { parts };
  }
  let m = /^([A-Za-z_$][\w$]*):"([^"]*)"$/.exec(text);
  if (m) return { probe: m[2], match: (n) => n.type === "Property" && keyName(n) === m[1] && stringValue(n.value) === m[2] };
  m = /^case"([^"]*)":return"([^"]*)"$/.exec(text);
  if (m) {
    return {
      probe: m[2],
      match: (n) => n.type === "SwitchCase" && stringValue(n.test) === m[1]
        && n.consequent.some((s) => s.type === "ReturnStatement" && stringValue(s.argument) === m[2]),
    };
  }
  m = /^case"([^"]*)":$/.exec(text);
  if (m) return { probe: m[1], match: (n) => n.type === "SwitchCase" && stringValue(n.test) === m[1] };
  m = /^([A-Za-z_$][\w$]*):$/.exec(text);
  if (m) return { probe: m[1], match: (n) => n.type === "Property" && keyName(n) === m[1] };
  m = /^\.([A-Za-z_$][\w$]*)$/.exec(text);
  if (m) {
    return {
      probe: m[1],
      match: (n) => n.type === "MemberExpression" && !n.computed
        && n.property.type === "Identifier" && n.property.name === m[1],
    };
  }
  return null;
}

// ── rules ───────────────────────────────────────────────────────────────

// Count each anchor's matches at the nearest distance in its module's reference graph.
function nearestPromptMatches(rule, hits, collect) {
  const found = new Map();
  for (const { module, node } of hits) {
    const scope = module.scope;
    const start = scope.unitAt(node.start);
    if (!start) continue;
    const seen = new Set([start]);
    let frontier = [start];
    for (let distance = 0; distance <= rule.reach && frontier.length; distance++) {
      const matches = new Set();
      for (const unit of frontier) collect(module, unit, matches);
      if (matches.size) {
        for (const match of matches) found.set(match, (found.get(match) || 0) + 1);
        break;
      }
      const next = [];
      for (const unit of frontier) for (const n of scope.edges.get(unit)) if (!seen.has(n)) { seen.add(n); next.push(n); }
      frontier = next;
    }
  }
  return found;
}

// A feature's prompt is the prose constant nearest the anchor. Two different
// constants at the nearest distance are ambiguous, never a coin toss.
function promptConstant(program, rule, hits) {
  const found = nearestPromptMatches(rule, hits, (module, unit, texts) => {
    for (const variable of unit.vars) {
      const value = program.valueOf(module, variable, 0);
      if (value !== null && value.length >= rule.min_chars && (value.match(/ /g) || []).length >= 8) texts.add(value);
    }
  });
  if (!found.size) throw new Fail("no_string_constant_near_anchor");
  if (found.size !== 1) throw new Fail("ambiguous_string_constants_near_anchor");
  const [[text, occurrences]] = found;
  return { match: "exact", text, occurrences };
}

// Record substantial static prose from the start and end of a returned
// template, leaving dynamic slots (such as the previous summary) unrecorded.
function promptTemplate(program, rule, hits) {
  const minChars = rule.min_chars || 200;
  const minSeg = rule.min_segment_chars || 20;
  const found = nearestPromptMatches(rule, hits, (module, unit, specs) => {
    walkShallow(unit.node, (node) => {
      if (node.type !== "ReturnStatement" || node.argument?.type !== "TemplateLiteral") return;
      const parts = program.render(module, node.argument);
      const staticPieces = parts.filter((p) => p !== DYN);
      const joined = staticPieces.join("");
      if (joined.length < minChars || (joined.match(/ /g) || []).length < 8) return;
      if (!parts.includes(DYN)) {
        specs.add(JSON.stringify({ match: "exact", text: joined }));
        return;
      }
      const longSegs = staticPieces.map((p) => p.trim()).filter((p) => p.length >= minSeg);
      if (longSegs.length < 2) return;
      const first = longSegs[0], last = longSegs[longSegs.length - 1];
      if (first !== last) specs.add(JSON.stringify({ match: "contains_all", text: first, requires: [first, last] }));
    });
  });
  if (!found.size) throw new Fail("no_prompt_template_near_anchor");
  if (found.size !== 1) throw new Fail("ambiguous_prompt_templates_near_anchor");
  const [[raw, occurrences]] = found;
  return { ...JSON.parse(raw), occurrences };
}

// A generated system prompt is a returned template, not a constant: its rule
// slots and session context are filled at run time. Follow the reference graph
// from the querySource anchor to the one large policy template, and record only
// its static opening. Names belong to the minifier; neither names nor prose are
// recognition rules. A tie is a failed extraction, never a guessed policy.
function systemTemplate(program, rule, hits) {
  const audit = rule.audit_requests ? classifierContract(program, hits) : null;
  const textHits = audit ? audit.textHits : hits;
  const found = new Set();
  const key = (m, unit) => `${m.id}:${unit.node.start}`;
  for (const { module, node } of textHits) {
    const start = module.scope.unitAt(node.start);
    if (!start) continue;
    const seen = new Set([key(module, start)]);
    let frontier = [{ module, unit: start }];
    for (let distance = 0; distance <= rule.reach && frontier.length; distance++) {
      const prefixes = new Set();
      for (const { module: m, unit } of frontier) {
        walkShallow(unit.node, (n) => {
          if (n.type !== "ReturnStatement" || n.argument?.type !== "TemplateLiteral") return;
          const parts = program.render(m, n.argument);
          const staticChars = parts.filter((p) => p !== DYN).join("").length;
          const opening = head(parts).text;
          if (staticChars >= rule.min_chars && opening.length >= rule.prefix_chars)
            prefixes.add(opening.slice(0, rule.prefix_chars));
        });
      }
      if (prefixes.size) { for (const prefix of prefixes) found.add(prefix); break; }
      const next = [];
      const add = (m, unit) => {
        if (unit && !seen.has(key(m, unit))) { seen.add(key(m, unit)); next.push({ module: m, unit }); }
      };
      for (const { module: m, unit } of frontier) {
        for (const n of m.scope.edges.get(unit)) add(m, n);
        for (const variable of unit.vars) {
          if (variable.defs[0]?.type !== "ImportBinding") continue;
          const f = program.functionOfVariable(m, variable, 0);
          if (f) add(f.module, f.module.scope.unitAt(f.fn.start));
        }
      }
      frontier = next;
    }
  }
  if (!found.size) throw new Fail("no_system_template_near_anchor");
  if (found.size !== 1) throw new Fail("ambiguous_system_templates");
  const spec = { match: "system_prefix", text: [...found][0], occurrences: textHits.length };
  if (audit) spec.request_contract = audit.contract;
  return spec;
}

// The subagent server-review sender shares the telemetry tag but not the text
// classifier's wire contract. Follow every read of its options object to the
// actual call: both branches must carry the same safeguard built in this scope.
// This classifies the producer; neither endpoint nor its support is inferred
// from max_tokens, a telemetry tag, or a word in a neighbouring function.
function serverReviewSender(program, module, owner, options, props) {
  const parents = new Map();
  walk(owner.body, (n, p) => parents.set(n, p));
  const decl = parents.get(options);
  if (decl?.type !== "VariableDeclarator" || decl.init !== options || decl.id.type !== "Identifier") return false;
  const scope = module.scope;
  const binding = (n) => n?.type === "Identifier" ? scope.resolved.get(n) : null;
  const declared = (v, declaration) => v?.defs.length === 1 && v.defs[0].node === declaration;
  const fixed = (v) => v?.defs.length === 1 && !v.references.some((r) => r.isWrite() && !r.init);
  // The declaration itself normally has an init write reference. Do not count
  // it as a consumer; all other references must be the two direct spreads.
  const ref = binding(decl.id);
  if (!declared(ref, decl) || !fixed(ref)) return false;
  const reads = ref.references.filter((r) => r.isRead());
  if (reads.length !== 2) return false;
  let safeguardBinding, senderBinding;
  const modes = new Set();
  for (const { identifier } of reads) {
    const spread = parents.get(identifier);
    const obj = parents.get(spread);
    const call = parents.get(obj);
    if (spread?.type !== "SpreadElement" || obj?.type !== "ObjectExpression"
        || obj.properties[0] !== spread || call?.type !== "CallExpression"
        || call.arguments.length !== 1 || call.arguments[0] !== obj) return false;
    const sender = binding(call.callee);
    if (!sender || (senderBinding && sender !== senderBinding)) return false;
    senderBinding = sender;
    const p = props(obj), extra = p.get("extraBodyParams"), body = props(extra);
    // No later spread or computed key may override the checked envelope.
    if (p.size !== obj.properties.length - 1 || !p.has("messages") || !p.has("tools")
        || !p.has("extraBetas") || p.has("querySource") || p.has("system")
        || body.size !== extra?.properties?.length) return false;
    const betas = p.get("extraBetas");
    const betaValues = betas?.type === "ArrayExpression" && betas.elements.map((value) => program.evaluate(module, value));
    // The SDK's beta tokens can be configured by the feature-flag helper and
    // are not constants here. Require a non-spread list of resolved entries.
    if (!betaValues || betas.elements.length < 2 || betas.elements.some((value, i) =>
      !betaValues[i] && !binding(value))) return false;
    const safeguard = binding(body.get("safeguards"));
    if (!fixed(safeguard) || (safeguardBinding && safeguard !== safeguardBinding)) return false;
    safeguardBinding = safeguard;
    const spec = safeguard.defs[0].node.init;
    if (spec?.type !== "ArrayExpression" || spec.elements.length !== 1) return false;
    const entry = props(spec.elements[0]);
    if (entry.size !== 2 || spec.elements[0]?.properties?.length !== 2
        || program.evaluate(module, entry.get("type")) !== "dangerous_tool_use"
        || !binding(entry.get("classifier_context"))) return false;
    const evaluate = p.get("askEvaluateRoute");
    const evaluateOn = evaluate?.value === true || (evaluate?.type === "UnaryExpression"
      && evaluate.operator === "!" && evaluate.argument?.value === 0);
    if (!evaluate && body.size === 1) modes.add("messages");
    else if (evaluateOn && body.size === 2
        && stringValue(props(body.get("subject")).get("type")) === "agent_work") modes.add("evaluate");
    else return false;
  }
  return modes.size === 2;
}

// Claude Code 2.1.337's hook_call_check server-review sender also shares
// querySource:"auto_mode" but pre-builds its evaluate_safeguards body via a
// local builder passed to bodyAsBuilt alongside askEvaluateRoute:!0 and
// messages:[]. Prove the options object goes straight to the sender call and
// the builder emits the same dangerous_tool_use safeguard + subject.type.
function bodyAsBuiltReviewSender(program, module, owner, options, props) {
  const p = props(options);
  if (p.size !== options.properties.length || p.has("system")) return false;
  const messages = p.get("messages");
  if (messages?.type !== "ArrayExpression" || messages.elements.length !== 0) return false;
  const evaluate = p.get("askEvaluateRoute");
  const evaluateOn = evaluate?.value === true || (evaluate?.type === "UnaryExpression"
    && evaluate.operator === "!" && evaluate.argument?.value === 0);
  if (!evaluateOn) return false;
  const parents = new Map();
  walk(owner.body, (n, par) => parents.set(n, par));
  const call = parents.get(options);
  if (call?.type !== "CallExpression" || call.arguments.length !== 1 || call.arguments[0] !== options
      || call.callee.type !== "Identifier" || !module.scope.resolved.get(call.callee)) return false;
  const builtCall = p.get("bodyAsBuilt");
  if (builtCall?.type !== "CallExpression" || builtCall.callee.type !== "Identifier") return false;
  const builder = program.functionOf(module, builtCall.callee);
  if (!builder) return false;
  const { module: bm, fn } = builder;
  const returns = [];
  walkShallow(fn.body, (n) => { if (n.type === "ReturnStatement") returns.push(n.argument); });
  if (returns.length !== 1 || returns[0]?.type !== "ObjectExpression") return false;
  const retProps = props(returns[0]);
  const subjectType = stringValue(props(retProps.get("subject")).get("type"));
  if (subjectType !== "tool_uses" && subjectType !== "agent_work") return false;
  const stream = retProps.get("stream");
  const streamOff = stream?.value === false || (stream?.type === "UnaryExpression"
    && stream.operator === "!" && stream.argument?.value === 1);
  if (!streamOff) return false;
  let validSafeguard = false;
  walkShallow(fn.body, (n) => {
    if (n.type !== "ObjectExpression") return;
    const sg = props(n).get("safeguards");
    if (sg?.type !== "ArrayExpression" || sg.elements.length !== 1) return;
    const elem = sg.elements[0];
    const entry = props(elem);
    if (entry.size !== 2 || elem?.properties?.length !== 2) return;
    if (program.evaluate(bm, entry.get("type")) !== "dangerous_tool_use") return;
    const ctx = entry.get("classifier_context");
    if (ctx?.type === "Identifier" && bm.scope.resolved.get(ctx)) validSafeguard = true;
  });
  return validSafeguard;
}

// Enumerate every anchored sender, then follow each text classifier's messages
// variable to the actual builder. An unknown sender invalidates the audit.
function classifierContract(program, hits) {
  if (program.unparseable.some((m) => m.source.includes("auto_mode") && m.source.includes("querySource")))
    throw new Fail("classifier_sender_module_unparseable");
  const owners = new Set(), builders = new Set(), contracts = new Set();
  const bindings = new Map(), textHits = [];
  let serverReviewEmitters = 0;
  const props = (n) => n?.type === "ObjectExpression" ? new Map(n.properties
    .filter((p) => p.type === "Property" && !p.computed).map((p) => [keyName(p), p.value])) : new Map();
  const userContent = (n) => {
    const p = props(n);
    return stringValue(p.get("role")) === "user" ? p.get("content") : null;
  };
  const same = (m, a, b) => {
    if (a?.type !== "Identifier" || b?.type !== "Identifier") return false;
    const variable = m.scope.resolved.get(a);
    return Boolean(variable && (variable === m.scope.resolved.get(b)
      || variable.defs.some((d) => d.name === b)));
  };
  const initial = (m, n) => {
    const variable = n?.type === "Identifier" && m.scope.resolved.get(n);
    const def = variable?.defs.length === 1 && variable.defs[0];
    return def?.type === "Variable" ? def.node.init : null;
  };
  const producer = (m, n, depth = 0) => {
    if (!n || depth > MAX_FOLD) return null;
    if (n.type === "Identifier") return producer(m, initial(m, n), depth + 1);
    if (n.type === "CallExpression" && n.callee.type === "Identifier")
      return program.functionOf(m, n.callee);
    if (n.type === "ArrayExpression") {
      const values = n.elements.filter((e) => !(e?.type === "SpreadElement"
        && e.argument.type === "ArrayExpression" && !e.argument.elements.length));
      return values.length === 1 && values[0]?.type === "SpreadElement"
        ? producer(m, values[0].argument, depth + 1) : null;
    }
    return null;
  };
  for (const { module: m, node, parent } of hits) {
    let owner = null;
    walk(m.ast, (n) => {
      if (FUNCTION.has(n.type) && n.start <= node.start && n.end >= node.end
          && (!owner || n.end - n.start < owner.end - owner.start)) owner = n;
    });
    const p = props(parent), model = p.get("model"), system = p.get("system");
    const modelVar = model?.type === "Identifier" && m.scope.resolved.get(model);
    const systemVar = system?.type === "Identifier" && m.scope.resolved.get(system);
    if (owner && modelVar && !p.has("system") && !p.has("messages")
        && serverReviewSender(program, m, owner, parent, props)) {
      serverReviewEmitters++;
      continue;
    }
    if (owner && !p.has("system") && p.has("bodyAsBuilt")
        && bodyAsBuiltReviewSender(program, m, owner, parent, props)) {
      serverReviewEmitters++;
      continue;
    }
    if (!owner || !modelVar || !systemVar) throw new Fail("classifier_sender_unaccounted");
    textHits.push({ module: m, node });
    const previous = bindings.get(owner);
    if (previous && (previous.model !== modelVar || previous.system !== systemVar))
      throw new Fail("classifier_sender_changes_context");
    bindings.set(owner, { model: modelVar, system: systemVar });
    owners.add(owner);
    const built = producer(m, p.get("messages"));
    if (!built) throw new Fail("classifier_messages_builder_unresolved");
    const { module: bm, fn } = built;
    builders.add(fn);
    const returns = [];
    walkShallow(fn.body, (n) => { if (n.type === "ReturnStatement") returns.push(n.argument); });
    if (returns.length !== 2 || returns.some((n) => n?.type !== "ArrayExpression"))
      throw new Fail("classifier_layout_branch_unaccounted");
    let sequence = null, suffix = null, combined = false, segmented = false;
    for (const array of returns) {
      for (const element of array.elements) {
        const content = userContent(element);
        if (content?.type === "ArrayExpression" && content.elements.length === 2
            && content.elements.every((e) => e?.type === "SpreadElement"
              && e.argument.type === "Identifier")) {
          if (combined) throw new Fail("classifier_layout_ambiguous");
          sequence = content.elements[0].argument;
          suffix = content.elements[1].argument;
          combined = true;
        }
      }
    }
    if (!combined) throw new Fail("classifier_combined_layout_unresolved");
    for (const array of returns) for (const element of array.elements) {
      const call = element?.type === "SpreadElement" && element.argument;
      if (call?.type !== "CallExpression" || call.callee.type !== "MemberExpression"
          || call.callee.computed || call.callee.property.name !== "map"
          || !same(bm, call.callee.object, sequence)) continue;
      const mapper = call.arguments[0], param = mapper?.params?.[0];
      const content = mapper?.type === "ArrowFunctionExpression" && userContent(mapper.body);
      if (content?.type !== "ArrayExpression" || content.elements.length !== 1
          || !same(bm, content.elements[0], param))
        throw new Fail("classifier_segmented_layout_unresolved");
      const tail = array.elements.find((e) => e?.type === "SpreadElement"
        && e.argument.type === "ConditionalExpression");
      const yes = tail?.argument.consequent, no = tail?.argument.alternate;
      if (yes?.type !== "ArrayExpression" || yes.elements.length !== 1
          || !same(bm, userContent(yes.elements[0]), suffix)
          || no?.type !== "ArrayExpression" || no.elements.length)
        throw new Fail("classifier_segmented_suffix_unresolved");
      segmented = true;
    }
    if (!segmented) throw new Fail("classifier_segmented_layout_unresolved");
    const blocks = initial(bm, sequence);
    if (blocks?.type !== "ArrayExpression") throw new Fail("classifier_envelope_unresolved");
    const markers = blocks.elements.filter((e) => e?.type === "ObjectExpression")
      .map((e) => props(e)).filter((p) => stringValue(p.get("type")) === "text")
      .map((p) => program.evaluate(bm, p.get("text")))
      .filter((s) => typeof s === "string").map((s) => s.trim());
    if (markers.length !== 2 || !TAG.test(markers[0])
        || markers[1] !== markers[0].replace("<", "</"))
      throw new Fail("classifier_envelope_unresolved");
    contracts.add(JSON.stringify({ opening: markers[0], closing: markers[1],
                                  layouts: ["combined", "segmented"] }));
  }
  if (contracts.size !== 1) throw new Fail("classifier_sender_contracts_differ");
  return { textHits, contract: { ...JSON.parse([...contracts][0]), emitters: textHits.length,
    owners: owners.size, builders: builders.size, all_senders_accounted: true,
    ...(serverReviewEmitters && { server_review_emitters: serverReviewEmitters }) } };
}

// Among the task-notification producers, exactly one builds its argument with a
// summary whose static head is followed by something dynamic, beside a body that
// opens with a tag around something dynamic and closes it. Summary and body must be
// properties of one object: pairing one producer's title with another's payload
// is the bug a single pattern once had to prevent.
function notificationTemplate(program, rule, hits) {
  const found = new Map();
  for (const { module, node, parent } of hits) {
    walkShallow(parent, (object) => {
      if (object.type !== "ObjectExpression") return;
      const props = new Map(object.properties.filter((p) => p.type === "Property").map((p) => [keyName(p), p.value]));
      const summary = props.get("summary"), body = props.get("body");
      if (!summary || !body || summary.type !== "TemplateLiteral") return;
      const title = head(program.render(module, summary));
      if (!title.dynamic || title.text.length < 4 || title.text.length > 120) return;
      let parts = null;
      if (body.type === "TemplateLiteral") parts = program.render(module, body);
      else if (body.type === "CallExpression" && body.callee.type === "Identifier") {
        const helper = program.functionOf(module, body.callee);
        const template = helper && returnedTemplate(helper.fn);
        if (template) parts = program.render(helper.module, template);
      }
      if (!parts) return;
      // Coalesce consecutive static strings around DYN slots so an optional dynamic
      // preamble before <tag>${body}</tag> (added in Claude Code 2.1.334) still matches.
      const seq = [];
      for (const p of parts) {
        if (p === DYN) seq.push(DYN);
        else if (seq.length && seq[seq.length - 1] !== DYN) seq[seq.length - 1] += p;
        else seq.push(p);
      }
      let tagName = null;
      for (let i = 0; i < seq.length; i++) {
        if (seq[i] === DYN) continue;
        const m = TAG.exec(seq[i]);
        if (!m) continue;
        const after = seq.slice(i + 1);
        const dynAt = after.indexOf(DYN);
        if (dynAt >= 0 && after.slice(dynAt + 1).some((p) => p !== DYN && p.includes(`</${m[1]}>`))) {
          tagName = m[1];
          break;
        }
      }
      if (!tagName) return;
      const key = JSON.stringify([title.text, tagName]);
      found.set(key, (found.get(key) || 0) + 1);
    });
  }
  if (!found.size) throw new Fail("no_notification_template_near_anchor");
  if (found.size !== 1) throw new Fail("ambiguous_notification_templates");
  const [prefix, tag] = JSON.parse([...found.keys()][0]);
  return { match: "contains_all", text: prefix, requires: [`<${tag}>`, `</${tag}>`], occurrences: 1 };
}

// Injected context is wrapped by a one-argument builder of the shape
//   (e) => `${OPEN}\n${e}\n${CLOSE}`
// found by that shape, never by the minifier's name for it, with OPEN and CLOSE
// folded to their constants. Two different pairs are ambiguous.
function isBuilder(fn) {
  if (fn.params.length !== 1 || fn.params[0].type !== "Identifier") return null;
  const template = returnedTemplate(fn);
  if (!template || template.expressions.length !== 3) return null;
  const cooked = template.quasis.map((q) => q.value.cooked);
  if (cooked.join("|") !== "|\n|\n|") return null;
  const [open, arg, close] = template.expressions;
  if (arg.type !== "Identifier" || arg.name !== fn.params[0].name) return null;
  if (open.type !== "Identifier" || close.type !== "Identifier") return null;
  return { open, close };
}

function wrapperPair(program, rule, builders) {
  if (!builders.length) throw new Fail("no_wrapper_builder_found");
  const pairs = new Set();
  for (const { module, open, close } of builders) {
    const a = program.evaluate(module, open), b = program.evaluate(module, close);
    if (a !== null && b !== null) pairs.add(JSON.stringify([a, b]));
  }
  if (!pairs.size) throw new Fail("wrapper_constants_unresolved");
  if (pairs.size !== 1) throw new Fail("ambiguous_wrapper_builders");
  const [opening, closing] = JSON.parse([...pairs][0]);
  if (!(opening.startsWith("<") && closing.startsWith("</"))) throw new Fail("wrapper_constants_are_not_tags");
  return { match: "wraps_whole_text", text: opening, requires: [opening, closing], occurrences: 1 };
}

// The client's system-prompt prefix selector (the function testing
// `.hasAppendSystemPrompt`) returns one of the client's own CLI/SDK opener
// sentences depending on interactive / non-interactive / append-prompt mode, or
// forwards `e.recorded`. Collect every string constant its return statements can
// evaluate to so downstream identity replacement covers all of them automatically.
function stringConstants(program, rule, hits) {
  const sets = new Set();
  for (const { module, node } of hits) {
    let owner = null;
    walk(module.ast, (n) => {
      if (FUNCTION.has(n.type) && n.start <= node.start && n.end >= node.end
          && (!owner || n.end - n.start < owner.end - owner.start)) owner = n;
    });
    if (!owner || owner.body.type !== "BlockStatement") continue;
    const values = [];
    walkShallow(owner.body, (n) => {
      if (n.type !== "ReturnStatement" || !n.argument) return;
      const value = program.evaluate(module, n.argument);
      if (value !== null && value.length >= (rule.min_chars || 20) && !values.includes(value))
        values.push(value);
    });
    if (values.length >= (rule.min_count || 2)) sets.add(JSON.stringify(values));
  }
  if (!sets.size) throw new Fail("no_string_constants_near_anchor");
  if (sets.size !== 1) throw new Fail("ambiguous_string_constant_sets");
  const texts = JSON.parse([...sets][0]);
  return { match: "exact", text: texts[0], texts, occurrences: texts.length };
}

// Built-in subagent definitions all carry `source:"built-in"`, `agentType`, and
// `getSystemPrompt`. Resolve each definition's `getSystemPrompt` to its leading
// static text and lift the opening identity sentence for every built-in agent
// whose prompt self-identifies with the client's brand.
function subagentPrompts(program, rule, hits) {
  const texts = [], seen = new Set();
  for (const { module, parent } of hits) {
    const props = objectProps(parent);
    const getPrompt = props.get("getSystemPrompt");
    if (!props.has("agentType") || !getPrompt) continue;
    const appendProp = props.get("appendSystemPrompt");
    if (appendProp && isTruthyLiteral(appendProp.value)) continue;
    let lead = null;
    const val = getPrompt.value;
    if (FUNCTION.has(val.type)) lead = program.fnLeadingText(module, val, 0);
    else if (val.type === "Identifier") {
      const target = program.functionOf(module, val, 0);
      lead = target ? program.fnLeadingText(target.module, target.fn, 0)
        : program.leadingText(module, val, 0);
    }
    if (!lead || !lead.text) continue;
    const sentence = firstSentence(lead.text);
    if (!sentence || sentence.length < (rule.min_chars || 16)) continue;
    if (rule.brand_filter !== false && !BRAND_CI.test(sentence)) continue;
    dedupePush(texts, seen, sentence);
  }
  if (!texts.length) throw new Fail("no_subagent_prompts_near_anchor");
  return { match: "prefix_list", text: texts[0], texts, occurrences: texts.length };
}

// Extract static leading prefixes from every bullet expression inside an array
// literal (unwrapping conditionals, logical &&, spreads, and helper calls).
function collectArrayPrefixes(program, module, arrayNode, minChars) {
  const out = [], seen = new Set();
  const visitExpr = (expr) => {
    if (!expr || isNullishNode(expr)) return;
    if (expr.type === "ConditionalExpression") {
      visitExpr(expr.consequent);
      visitExpr(expr.alternate);
      return;
    }
    if (expr.type === "LogicalExpression" && expr.operator === "&&") {
      visitExpr(expr.right);
      return;
    }
    if (expr.type === "SpreadElement") {
      if (expr.argument.type === "ArrayExpression") {
        for (const el of expr.argument.elements) visitExpr(el);
      } else if (expr.argument.type === "ConditionalExpression") {
        for (const branch of [expr.argument.consequent, expr.argument.alternate]) {
          if (branch.type === "ArrayExpression") for (const el of branch.elements) visitExpr(el);
        }
      }
      return;
    }
    const lead = program.leadingText(module, expr, 0);
    if (!lead) return;
    const trimmed = lead.text.trim();
    if (!trimmed || trimmed.startsWith("# ") || trimmed.length < minChars) return;
    dedupePush(out, seen, trimmed);
  };
  for (const el of arrayNode.elements) visitExpr(el);
  return out;
}

// Follow a `latestModels` section renderer (e.g. `latestModels: (s) => uUs(s, o)`)
// to the `# Environment` product-marketing bullet builder and lift every bullet's
// static leading prefix.
function resolveRendererTarget(program, module, node) {
  if (!node) return null;
  if (node.type === "Identifier") return program.functionOf(module, node, 0);
  if (!FUNCTION.has(node.type)) return null;
  let bodyExpr = node.body;
  if (bodyExpr.type === "BlockStatement") {
    const returns = [];
    walkShallow(bodyExpr, (n) => { if (n.type === "ReturnStatement" && n.argument) returns.push(n.argument); });
    if (returns.length === 1 && returns[0].type === "CallExpression" && returns[0].callee.type === "Identifier") {
      const target = program.functionOf(module, returns[0].callee, 0);
      if (target) return target;
    }
    return { module, fn: node };
  }
  if (bodyExpr.type === "CallExpression" && bodyExpr.callee.type === "Identifier") {
    const target = program.functionOf(module, bodyExpr.callee, 0);
    if (target) return target;
  }
  return { module, fn: node };
}

function environmentBullets(program, rule, hits) {
  const minChars = rule.min_chars || 20;
  const propKey = rule.anchor.startsWith(".") ? rule.anchor.slice(1) : rule.anchor;
  const sets = new Set();
  const key = (m, unit) => `${m.id}:${unit.node.start}`;
  for (const { module, node } of hits) {
    const start = module.scope.unitAt(node.start);
    if (!start) continue;
    const seen = new Set([key(module, start)]);
    let frontier = [{ module, unit: start }];
    let matchedInHit = false;
    for (let distance = 0; distance <= (rule.reach || 4) && frontier.length && !matchedInHit; distance++) {
      for (const { module: m, unit } of frontier) {
        walk(unit.node, (n) => {
          if (n.type !== "Property" || keyName(n) !== propKey) return;
          const target = resolveRendererTarget(program, m, n.value);
          if (!target) return;
          const bullets = [], bSeen = new Set();
          walkShallow(target.fn.body, (inner) => {
            if (inner.type !== "ArrayExpression") return;
            const extracted = collectArrayPrefixes(program, target.module, inner, minChars);
            if (extracted.length >= (rule.min_count || 2)) {
              for (const b of extracted) dedupePush(bullets, bSeen, b);
            }
          });
          if (bullets.length >= (rule.min_count || 2)) {
            sets.add(JSON.stringify(bullets));
            matchedInHit = true;
          }
        });
      }
      if (matchedInHit) break;
      const next = [];
      const add = (m, unit) => {
        if (unit && !seen.has(key(m, unit))) { seen.add(key(m, unit)); next.push({ module: m, unit }); }
      };
      for (const { module: m, unit } of frontier) {
        for (const nb of m.scope.edges.get(unit)) add(m, nb);
        for (const variable of unit.vars) {
          if (variable.defs[0]?.type !== "ImportBinding") continue;
          const f = program.functionOfVariable(m, variable, 0);
          if (f) add(f.module, f.module.scope.unitAt(f.fn.start));
        }
      }
      frontier = next;
    }
  }
  if (!sets.size) throw new Fail("no_environment_bullets_near_anchor");
  if (sets.size !== 1) throw new Fail("ambiguous_environment_bullets");
  const texts = JSON.parse([...sets][0]);
  return { match: "prefix_list", text: texts[0], texts, occurrences: texts.length };
}

// Follow `lineage:"descendant"` inside the inbound-message wrapper dispatcher:
// 1) Its enclosing call leads to the peer-message wrapper module (`ZWn`), whose
//    header/trailer arrays and return template define all peer headers & trailers.
// 2) Sibling `case "plugin":` and `case "human":` branches inside the same switch
//    lead to the queued plugin/user mid-turn & between-turns wrapper trailers.
function collectPeerModuleWrappers(program, peerMod, peerFn, headers, hSeen, trailers, tSeen) {
  const headerVarTemplates = [];
  for (const stmt of peerMod.ast.body) {
    const decl = stmt.type === "ExportNamedDeclaration" ? stmt.declaration : stmt;
    if (decl?.type !== "VariableDeclaration") continue;
    for (const d of decl.declarations) {
      if (d.init?.type !== "ArrayExpression") continue;
      for (const el of d.init.elements) {
        if (!el || el.type === "SpreadElement") continue;
        const val = program.evaluate(peerMod, el);
        if (typeof val !== "string") continue;
        if (val.startsWith("\n\n")) {
          const trimmed = val.trim();
          if (BRAND_CS.test(trimmed)) dedupePush(trailers, tSeen, trimmed);
        } else if (val.endsWith("\n") && !val.includes("\n\n")) {
          const trimmed = val.trim();
          if (BRAND_CS.test(trimmed)) {
            dedupePush(headers, hSeen, trimmed);
            headerVarTemplates.push(el);
          }
        }
      }
    }
  }
  // Lift base stem constants interpolated inside header templates (e.g. `h3t` in
  // `${h3t}:` and `${h3t} while you were working:`) so the bare header is covered.
  const collectHeaderStems = (node, depth = 0) => {
    if (!node || depth > MAX_FOLD) return;
    if (node.type === "TemplateLiteral") {
      for (const expr of node.expressions) collectHeaderStems(expr, depth + 1);
    } else if (node.type === "Identifier") {
      const val = program.evaluate(peerMod, node);
      if (typeof val === "string" && !val.includes("\n") && BRAND_CS.test(val)) {
        dedupePush(headers, hSeen, val);
      }
      const v = peerMod.scope.resolved.get(node);
      if (v?.defs.length === 1 && v.defs[0].type === "Variable") {
        collectHeaderStems(v.defs[0].node.init, depth + 1);
      }
    }
  };
  for (const el of headerVarTemplates) collectHeaderStems(el);
  // Also evaluate header & trailer branches directly from the peer wrapper's return template.
  if (peerFn?.body) {
    walkShallow(peerFn.body, (n) => {
      if (n.type !== "ReturnStatement" || n.argument?.type !== "TemplateLiteral") return;
      const tpl = n.argument;
      const q = tpl.quasis.map((x) => x.value.cooked ?? "");
      if (tpl.expressions.length >= 3 && q.some((s) => s.includes("\n\n"))) {
        for (const h of program.possibleValues(peerMod, tpl.expressions[0])) {
          if (!h.includes("\n") && BRAND_CS.test(h)) dedupePush(headers, hSeen, h);
        }
        collectHeaderStems(tpl.expressions[0]);
        const sepIdx = q.findIndex((s) => s.includes("\n\n"));
        if (sepIdx >= 0 && sepIdx < tpl.expressions.length) {
          const tailExprs = tpl.expressions.slice(sepIdx);
          let acc = [""];
          for (const ex of tailExprs) {
            const vals = program.possibleValues(peerMod, ex);
            if (!vals.length) { acc = []; break; }
            const next = [];
            for (const a of acc) for (const b of vals) {
              next.push(a + b);
              if (next.length >= MAX_BRANCHES) break;
            }
            acc = next;
          }
          for (const tr of acc) {
            const trimmed = tr.trim();
            if (trimmed && BRAND_CS.test(trimmed)) dedupePush(trailers, tSeen, trimmed);
          }
        }
      }
    });
  }
}

function collectCallTrailingParagraphs(program, module, expr, out, seen, depth = 0) {
  if (!expr || depth > MAX_FOLD) return;
  if (expr.type === "ConditionalExpression") {
    collectCallTrailingParagraphs(program, module, expr.consequent, out, seen, depth + 1);
    collectCallTrailingParagraphs(program, module, expr.alternate, out, seen, depth + 1);
    return;
  }
  const trail = program.trailingText(module, expr, depth);
  if (trail && trail.text) {
    const parts = trail.text.split(/\n\n+/);
    const last = parts[parts.length - 1].trim();
    if (last && BRAND_CS.test(last)) dedupePush(out, seen, last);
    if (trail.complete) return;
  }
  if (expr.type === "CallExpression" && expr.callee.type === "Identifier") {
    const target = program.functionOf(module, expr.callee, depth + 1);
    if (target?.fn?.body) {
      if (target.fn.body.type !== "BlockStatement") {
        collectCallTrailingParagraphs(program, target.module, target.fn.body, out, seen, depth + 1);
      } else {
        walkShallow(target.fn.body, (n) => {
          if (n.type === "ReturnStatement" && n.argument) {
            collectCallTrailingParagraphs(program, target.module, n.argument, out, seen, depth + 1);
          }
        });
      }
    }
  }
}

function peerWrappers(program, rule, hits) {
  const headers = [], hSeen = new Set();
  const trailers = [], tSeen = new Set();
  const visitedPeerFns = new Set();
  for (const { module, node } of hits) {
    const owner = enclosingFunction(module, node);
    if (!owner) continue;
    // 1. Find the enclosing call containing the `lineage:"descendant"` property -> peer wrapper fn.
    let callNode = null;
    walk(owner.body, (n) => {
      if (n.type === "CallExpression" && n.callee.type === "Identifier"
          && n.start <= node.start && n.end >= node.end
          && (!callNode || n.end - n.start < callNode.end - callNode.start)) {
        callNode = n;
      }
    });
    if (callNode) {
      const target = program.functionOf(module, callNode.callee, 0);
      if (target) {
        const fnKey = `${target.module.id}:${target.fn.start}`;
        if (!visitedPeerFns.has(fnKey)) {
          visitedPeerFns.add(fnKey);
          collectPeerModuleWrappers(program, target.module, target.fn, headers, hSeen, trailers, tSeen);
        }
      }
    }
    // 2. If `owner` dispatches inbound origins via switch, extract plugin/human queued trailers too.
    walkShallow(owner.body, (n) => {
      if (n.type !== "SwitchCase") return;
      const tag = stringValue(n.test);
      if (tag !== "plugin" && tag !== "human" && tag !== "auto-continuation") return;
      for (const stmt of n.consequent) {
        walkShallow(stmt, (inner) => {
          if (inner.type === "ReturnStatement" && inner.argument) {
            collectCallTrailingParagraphs(program, module, inner.argument, trailers, tSeen, 0);
          }
        });
      }
    });
  }
  // Put shortest bare stem header first when present, keeping deterministic order.
  headers.sort((a, b) => a.length - b.length || a.localeCompare(b));
  if (!headers.length) throw new Fail("no_peer_wrapper_headers_near_anchor");
  if (!trailers.length) throw new Fail("no_peer_wrapper_trailers_near_anchor");
  const texts = [...new Set([...headers, ...trailers])];
  return {
    match: "exact_set",
    text: headers[0] || trailers[0],
    headers,
    trailers,
    texts,
    occurrences: texts.length,
  };
}

// Check whether an expression resolves to a TemplateLiteral constant (i.e. a
// deferred-tool header interpolating the ToolSearch tool name constant).
function isTemplateBound(program, module, node, depth = 0) {
  if (!node || depth > MAX_FOLD) return false;
  if (node.type === "TemplateLiteral" && node.expressions.length > 0) return true;
  if (node.type === "Identifier") {
    const v = module.scope.resolved.get(node);
    if (!v || v.defs.length !== 1) return false;
    const def = v.defs[0];
    if (def.type === "Variable") return isTemplateBound(program, module, def.node.init, depth + 1);
    if (def.type === "ImportBinding" && def.node.type === "ImportSpecifier") {
      const name = def.node.imported.name ?? def.node.imported.value;
      for (const { module: m, local } of program.exports.get(name) || []) {
        if (!m.ast) continue;
        const ev = m.scope.variable(local);
        if (ev?.defs.length === 1 && ev.defs[0].type === "Variable"
            && isTemplateBound(program, m, ev.defs[0].node.init, depth + 1)) return true;
      }
    }
  }
  return false;
}

// Collect branches of a ConditionalExpression (or identifier bound to one) in
// default-first order (alternate before consequent) when requested.
function collectLeafExprs(module, node, out, depth = 0) {
  if (!node || depth > MAX_FOLD) return;
  if (node.type === "ConditionalExpression") {
    collectLeafExprs(module, node.alternate, out, depth + 1);
    collectLeafExprs(module, node.consequent, out, depth + 1);
    return;
  }
  if (node.type === "Identifier") {
    const v = module.scope.resolved.get(node);
    if (v?.defs.length === 1 && v.defs[0].type === "Variable"
        && v.defs[0].node.init?.type === "ConditionalExpression") {
      collectLeafExprs(module, v.defs[0].node.init, out, depth + 1);
      return;
    }
  }
  out.push(node);
}

// Extract the 4 runtime listing surfaces from their structural anchors:
// - agent_headers from `case "agent_listing_delta":`
// - deferred_headers from `case "deferred_tools_delta":`
// - skill_headers from `skill_listing:`
// - agent_guides from `source:"built-in"` agent objects whose description mentions Claude/Anthropic
function runtimeListings(program, rule, hits) {
  const agentHeaders = [], aSeen = new Set();
  const deferredHeaders = [], dSeen = new Set();
  const skillHeaders = [], sSeen = new Set();
  const agentGuides = [], gSeen = new Set();

  for (const { tag, module, node, parent } of hits) {
    if (tag === 'case"agent_listing_delta":') {
      // Find the header ternary testing `.isInitial` (or the first header variable
      // interpolated before `\n` alongside addedLines).
      for (const stmt of node.consequent) {
        walk(stmt, (n) => {
          if (n.type === "ConditionalExpression"
              && n.test.type === "MemberExpression" && !n.test.computed
              && n.test.property.type === "Identifier" && n.test.property.name === "isInitial") {
            for (const branch of [n.consequent, n.alternate]) {
              const val = program.evaluate(module, branch);
              if (typeof val === "string" && val.trim().endsWith(":")) {
                dedupePush(agentHeaders, aSeen, val);
              }
            }
          }
        });
      }
    } else if (tag === 'case"deferred_tools_delta":') {
      const primary = [], secondary = [];
      for (const stmt of node.consequent) {
        walk(stmt, (n) => {
          if (n.type !== "TemplateLiteral" || n.expressions.length < 2) return;
          const cooked1 = n.quasis[1]?.value.cooked ?? "";
          if (!cooked1.startsWith("\n")) return;
          const leaves = [];
          collectLeafExprs(module, n.expressions[0], leaves);
          const bucket = leaves.length > 1 ? primary : secondary;
          for (const leaf of leaves) {
            if (!isTemplateBound(program, module, leaf)) continue;
            const val = program.evaluate(module, leaf);
            if (typeof val === "string" && val.trim()) {
              bucket.push(val);
            } else {
              const lead = program.leadingText(module, leaf, 0);
              if (lead && lead.text.trim()) bucket.push(lead.text);
            }
          }
        });
      }
      for (const h of [...primary, ...secondary]) dedupePush(deferredHeaders, dSeen, h);
    } else if (tag === "skill_listing:") {
      if (!FUNCTION.has(node.value.type)) continue;
      // Collect array-destructured conditional pairs `let [o, s] = cond ? [a, b] : [c, d]`
      // with the default (alternate) branch first so the base header leads `skill_headers`.
      const envList = [];
      walkShallow(node.value.body, (n) => {
        if (n.type !== "VariableDeclarator" || n.id.type !== "ArrayPattern"
            || n.init?.type !== "ConditionalExpression") return;
        const branches = [n.init.alternate, n.init.consequent];
        for (const branch of branches) {
          if (branch.type !== "ArrayExpression" || branch.elements.length !== n.id.elements.length) continue;
          const env = new Map();
          let ok = true;
          for (let i = 0; i < n.id.elements.length; i++) {
            const pat = n.id.elements[i];
            const v = pat?.type === "Identifier" ? module.scope.resolved.get(pat) : null;
            const val = program.evaluate(module, branch.elements[i]);
            if (!v || typeof val !== "string") { ok = false; break; }
            env.set(v, val);
          }
          if (ok) envList.push(env);
        }
      });
      if (!envList.length) envList.push(new Map());
      // Find `content:` property inside the handler (ternary of alternate Skill-tool
      // branch and consequent script branch, or direct template literal).
      const contentBranches = [];
      walkShallow(node.value.body, (n) => {
        if (n.type !== "Property" || keyName(n) !== "content") return;
        if (n.value.type === "ConditionalExpression") {
          contentBranches.push(n.value.alternate, n.value.consequent);
        } else {
          contentBranches.push(n.value);
        }
      });
      for (const expr of contentBranches) {
        for (const env of envList) {
          const lead = program.leadingText(module, expr, 0, env);
          if (!lead || !lead.text) continue;
          const firstLine = lead.text.split(/\r?\n/, 1)[0].trim();
          if (firstLine) dedupePush(skillHeaders, sSeen, firstLine);
        }
      }
    } else if (tag === 'source:"built-in"') {
      const props = objectProps(parent);
      const typeProp = props.get("agentType");
      const descProp = props.get("whenToUse");
      if (!typeProp || !descProp) continue;
      const name = program.evaluate(module, typeProp.value);
      if (typeof name !== "string" || !name.trim() || gSeen.has(name)) continue;
      let lead = null;
      if (descProp.kind === "get" && FUNCTION.has(descProp.value.type)) {
        lead = program.fnLeadingText(module, descProp.value, 0);
      } else {
        lead = program.leadingText(module, descProp.value, 0);
      }
      const desc = lead?.text?.trim();
      if (!desc || !BRAND_CI.test(desc)) continue;
      gSeen.add(name);
      agentGuides.push({ name: name.trim(), description: desc });
    }
  }

  if (!agentHeaders.length) throw new Fail("no_agent_listing_headers_near_anchor");
  if (!deferredHeaders.length) throw new Fail("no_deferred_tool_headers_near_anchor");
  if (!skillHeaders.length) throw new Fail("no_skill_listing_headers_near_anchor");
  if (!agentGuides.length) throw new Fail("no_agent_guides_near_anchor");
  const texts = [...new Set([...agentHeaders, ...deferredHeaders, ...skillHeaders])];
  return {
    match: "exact_set",
    text: texts[0],
    agent_headers: agentHeaders,
    deferred_headers: deferredHeaders,
    skill_headers: skillHeaders,
    agent_guides: agentGuides,
    texts,
    occurrences: texts.length,
  };
}

// ── main ────────────────────────────────────────────────────────────────

function extract(data, rules) {
  const program = new Program(data);
  const anchors = new Map();                   // rule name → {anchor, hits}
  const builders = [];
  for (const [name, rule] of Object.entries(rules)) {
    if (rule.rule === "wrapper_pair") continue;
    const anchor = anchorOf(rule.anchor);
    if (!anchor) throw new Error(`rule ${name}: anchor notation not understood`);
    anchors.set(name, { anchor, hits: [] });
  }
  const wantBuilders = Object.values(rules).some((r) => r.rule === "wrapper_pair");
  program.scan((module, ast) => {
    const probes = [];
    for (const entry of anchors.values()) {
      if (entry.anchor.parts) {
        const matchedParts = entry.anchor.parts.filter((p) => module.source.includes(p.probe));
        if (matchedParts.length) probes.push({ entry, parts: matchedParts });
      } else if (module.source.includes(entry.anchor.probe)) {
        probes.push({ entry, parts: null });
      }
    }
    const builderish = wantBuilders && module.source.includes("`${");
    if (!probes.length && !builderish) return;
    walk(ast, (node, parent) => {
      for (const { entry, parts } of probes) {
        if (parts) {
          for (const part of parts) {
            if (part.match(node)) { entry.hits.push({ tag: part.tag, module, node, parent }); module.keep = true; }
          }
        } else if (entry.anchor.match(node)) {
          entry.hits.push({ module, node, parent });
          module.keep = true;
        }
      }
      if (builderish && FUNCTION.has(node.type)) {
        const b = isBuilder(node);
        if (b) { builders.push({ module, ...b }); module.keep = true; }
      }
    });
  });
  const features = {}, failed = {};
  for (const [name, rule] of Object.entries(rules)) {
    try {
      if (rule.rule === "wrapper_pair") { features[name] = wrapperPair(program, rule, builders); continue; }
      const { anchor, hits } = anchors.get(name);
      if (!hits.length) {
        // A module we could not read that mentions the anchor's value: say so,
        // rather than claim the feature is gone.
        const probeList = anchor.parts ? anchor.parts.map((p) => p.probe) : [anchor.probe];
        const unread = program.unparseable.some((m) => probeList.some((p) => m.source.includes(p)));
        throw new Fail(unread ? "anchor_module_unparseable" : ABSENT);
      }
      if (rule.rule === "module_string_constant") features[name] = promptConstant(program, rule, hits);
      else if (rule.rule === "module_prompt_template") features[name] = promptTemplate(program, rule, hits);
      else if (rule.rule === "string_constants") features[name] = stringConstants(program, rule, hits);
      else if (rule.rule === "system_template") features[name] = systemTemplate(program, rule, hits);
      else if (rule.rule === "notification_template") features[name] = notificationTemplate(program, rule, hits);
      else if (rule.rule === "subagent_prompts") features[name] = subagentPrompts(program, rule, hits);
      else if (rule.rule === "environment_bullets") features[name] = environmentBullets(program, rule, hits);
      else if (rule.rule === "peer_wrappers") features[name] = peerWrappers(program, rule, hits);
      else if (rule.rule === "runtime_listings") features[name] = runtimeListings(program, rule, hits);
      else throw new Error(`rule ${name}: unknown rule ${rule.rule}`);
    } catch (exc) {
      if (!(exc instanceof Fail)) throw exc;
      failed[name] = exc.message;
    }
  }
  return { features, failed };
}

const rules = JSON.parse(readFileSync(0, "utf8"));
const data = readFileSync(process.argv[2]);
process.stdout.write(JSON.stringify(extract(data, rules)) + "\n");
