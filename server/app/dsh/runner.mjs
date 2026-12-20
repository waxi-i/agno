// Host shim that runs one dsh-market (DeepSeek Harness) plugin outside DSH.
//
// A dsh plugin is an npm package whose entry exports `apply(ctx, config)`. Inside
// DSH, `ctx` is a cordis context; here it is a small stand-in that records what the
// plugin registers: model tools (`ctx.tools.register`) and skills
// (`ctx.skills.registerProvider`). Anything that needs the DSH desktop or web UI
// (slots, pages, sessions, model calls) is not available and is reported back.
//
//   node runner.mjs <package dir> --probe   load, print the manifest as one JSON line, exit
//   node runner.mjs <package dir>           load, then serve JSON-lines requests on stdin
//
// Requests:  {"id": 1, "method": "call", "name": "<tool>", "args": {...}}
// Responses: {"id": 1, "ok": true, "text": "..."} or {"id": 1, "ok": false, "error": "..."}
// stdout carries only protocol lines; the plugin's console output goes to stderr.

import { readFileSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { createInterface } from 'node:readline'

const send = (message) => process.stdout.write(JSON.stringify(message) + '\n')
const writeErr = (...parts) => process.stderr.write(parts.map(String).join(' ') + '\n')
for (const level of ['log', 'info', 'debug', 'warn', 'error', 'trace']) console[level] = (...a) => writeErr(`[${level}]`, ...a)

const packageDir = resolve(process.argv[2] || '.')
const probe = process.argv.includes('--probe')
const config = JSON.parse(process.env.DSH_PLUGIN_CONFIG || '{}')

// ---------------------------------------------------------------------------
// Parameter schemas: dsh accepts a JSON Schema object or a property map
// ({ name: { type, required: true, description } }); the model gets JSON Schema
// ---------------------------------------------------------------------------

function valueSchema(spec) {
  if (!spec || typeof spec !== 'object' || Array.isArray(spec)) return {}
  const out = {}
  for (const [key, value] of Object.entries(spec)) {
    if (key === 'required' && typeof value === 'boolean') continue
    if (key === 'type' && value === 'json') continue // any JSON value
    if (key === 'properties' && value && typeof value === 'object') {
      out.properties = Object.fromEntries(Object.entries(value).map(([k, v]) => [k, valueSchema(v)]))
      const req = Object.entries(value).filter(([, v]) => v && v.required === true).map(([k]) => k)
      const declared = Array.isArray(spec.required) ? spec.required : []
      if (req.length || declared.length) out.required = [...new Set([...declared, ...req])]
      continue
    }
    if (key === 'items') { out.items = valueSchema(value); continue }
    out[key] = value
  }
  return out
}

function parameterSchema(parameters) {
  if (!parameters || typeof parameters !== 'object') return { type: 'object', properties: {} }
  if (parameters.type === 'object' || parameters.properties) {
    return valueSchema({ ...parameters, type: 'object', properties: parameters.properties || {} })
  }
  return valueSchema({ type: 'object', properties: parameters })
}

// ---------------------------------------------------------------------------
// The stand-in context
// ---------------------------------------------------------------------------

const tools = new Map()
const skillProviders = []
const unsupported = new Set()
globalThis.__dshUnsupported = unsupported // stand-ins for DSH-only packages record here too

function makeLogger(name) {
  const log = (...a) => writeErr(`[${name}]`, ...a)
  for (const level of ['info', 'warn', 'error', 'debug', 'success']) log[level] = (...a) => writeErr(`[${name}:${level}]`, ...a)
  return log
}

const disposer = () => {}
const noop = () => disposer

function unavailable(path) {
  // A service the plugin asked for that only DSH itself has: calling it is recorded,
  // and returns a value that can be called or awaited without throwing at once
  const fn = function () { unsupported.add(path); return undefined }
  return new Proxy(fn, {
    get(_t, prop) {
      if (prop === 'then') return undefined // not a promise
      if (typeof prop === 'symbol') return undefined
      unsupported.add(`${path}.${String(prop)}`)
      return unavailable(`${path}.${String(prop)}`)
    },
    apply() { unsupported.add(path); return undefined },
  })
}

// Services: what DSH's own packages provide is missing, but plugins in one package
// (a bundle) can provide services to each other with ctx.set / ctx.provide or a
// Service subclass, and wait for them with ctx.inject
const BUILTIN = new Set(['tools', 'skills', 'logger', 'config', 'locale', 'baseDir'])
const services = new Map()
const waiting = [] // [deps, fn] from ctx.inject, run once their services exist

const hasService = (name) => BUILTIN.has(name) || services.has(name)

function requiredDeps(deps) {
  if (Array.isArray(deps)) return deps.map(String)
  if (deps && typeof deps === 'object') {
    return Object.entries(deps).filter(([, v]) => !(v && typeof v === 'object' && v.required === false)).map(([k]) => k)
  }
  return []
}

async function runInject(deps, fn, context) {
  try {
    await fn(context)
  } catch (error) {
    writeErr(`[inject ${deps.join(',')}]`, error?.stack || error)
  }
}

function flushWaiting(force = false) {
  const ready = []
  for (let i = waiting.length - 1; i >= 0; i--) {
    const [deps, fn, context] = waiting[i]
    const missing = deps.filter((d) => !hasService(d.split('.')[0]))
    if (missing.length === 0 || force) {
      if (missing.length) for (const d of missing) unsupported.add(`service:${d}`)
      waiting.splice(i, 1)
      ready.push(runInject(deps, fn, context))
    }
  }
  return Promise.all(ready)
}

function setService(name, value) {
  services.set(String(name), value)
  flushWaiting()
  return () => services.delete(String(name))
}

function makeContext(pluginConfig) {
  const base = {
    tools: {
      register(definition) {
        if (!definition || typeof definition.name !== 'string' || typeof definition.execute !== 'function') {
          throw new Error('ctx.tools.register: a tool needs a name and an execute function')
        }
        tools.set(definition.name, definition)
        return () => tools.delete(definition.name)
      },
    },
    skills: {
      registerProvider(factory) {
        skillProviders.push(typeof factory === 'function' ? factory() : factory)
        return disposer
      },
    },
    locale: { register: noop, get: () => undefined },
    logger: makeLogger,
    on: noop,
    once: noop,
    off: noop,
    emit: () => undefined,
    parallel: async () => undefined,
    serial: async () => undefined,
    effect(fn) {
      try {
        const r = fn()
        return typeof r === 'function' ? r : disposer
      } catch (e) {
        writeErr('[effect]', e?.stack || e)
        return disposer
      }
    },
    inject(deps, fn) {
      if (typeof fn !== 'function') return disposer
      const required = requiredDeps(deps)
      waiting.push([required, fn, ctx])
      flushWaiting()
      return disposer
    },
    plugin(plugin, cfg) {
      applyPlugin(plugin, cfg, '(ctx.plugin)').catch((e) => writeErr('[plugin]', e?.stack || e))
      return disposer
    },
    get(name) {
      if (services.has(String(name))) return services.get(String(name))
      if (BUILTIN.has(String(name))) return base[name]
      unsupported.add(`ctx.get(${String(name)})`)
      return undefined
    },
    set: setService,
    provide(name, value) {
      if (value !== undefined) setService(name, value)
      return disposer
    },
    config: pluginConfig,
    baseDir: process.cwd(),
  }
  base.logger.info = (...a) => writeErr('[info]', ...a)
  base.logger.warn = (...a) => writeErr('[warn]', ...a)
  base.logger.error = (...a) => writeErr('[error]', ...a)
  base.logger.debug = (...a) => writeErr('[debug]', ...a)
  const ctx = new Proxy(base, {
    get(target, prop) {
      if (prop in target) return target[prop]
      if (typeof prop === 'symbol' || prop === 'then') return undefined
      if (services.has(prop)) return services.get(prop)
      return unavailable(`ctx.${String(prop)}`)
    },
    set(target, prop, value) {
      // cordis services are also assigned as ctx[name] = value
      services.set(String(prop), value)
      flushWaiting()
      return true
    },
  })
  return ctx
}

// ---------------------------------------------------------------------------
// Loading the plugin
// ---------------------------------------------------------------------------

const ownPackage = JSON.parse(readFileSync(join(packageDir, 'package.json'), 'utf8'))
const hostModules = resolve(packageDir, '..', '..', 'node_modules')

function exportTarget(value) {
  while (value && typeof value === 'object' && !Array.isArray(value)) {
    value = value.import ?? value.node ?? value.default ?? value.require
  }
  return Array.isArray(value) ? exportTarget(value[0]) : value
}

function packageEntry(dir, pkg, subpath) {
  const exports = pkg.exports
  if (typeof exports === 'string' || Array.isArray(exports)) {
    if (subpath === '.') return resolve(dir, exportTarget(exports))
  } else if (exports && typeof exports === 'object') {
    const keyed = Object.keys(exports).some((k) => k.startsWith('.'))
    const target = keyed ? exports[subpath] : subpath === '.' ? exports : undefined
    const file = exportTarget(target)
    if (typeof file === 'string') return resolve(dir, file)
    if (keyed) throw new Error(`${pkg.name} does not export ${subpath}`)
  }
  if (subpath === '.') return resolve(dir, pkg.main || 'index.js')
  return resolve(dir, subpath)
}

// "pkg", "pkg/sub" or "@scope/pkg/sub": this package, or one in its node_modules
function resolveModule(specifier) {
  const parts = specifier.split('/')
  const nameLength = specifier.startsWith('@') ? 2 : 1
  const name = parts.slice(0, nameLength).join('/')
  const subpath = parts.length > nameLength ? `./${parts.slice(nameLength).join('/')}` : '.'
  if (name === ownPackage.name) return packageEntry(packageDir, ownPackage, subpath)
  for (const root of [join(packageDir, 'node_modules'), hostModules]) {
    const dir = join(root, name)
    try {
      const pkg = JSON.parse(readFileSync(join(dir, 'package.json'), 'utf8'))
      return packageEntry(dir, pkg, subpath)
    } catch (error) {
      if (error?.code !== 'ENOENT') throw error
    }
  }
  throw new Error(`cannot find module ${specifier} (a DSH built-in plugin, not available here)`)
}

function defaultConfig(mod, cfg) {
  const schema = mod && mod.Config
  try {
    if (schema && schema['~standard'] && typeof schema['~standard'].validate === 'function') {
      const result = schema['~standard'].validate(cfg)
      if (result && 'value' in result) return result.value
    }
    if (typeof schema === 'function') return schema(cfg) ?? cfg
  } catch (error) {
    writeErr('[config]', error?.message || error)
  }
  return cfg
}

const isClass = (fn) => typeof fn === 'function' && /^class[\s{]/.test(Function.prototype.toString.call(fn))

async function applyPlugin(mod, cfg, label) {
  if (mod && typeof mod === 'object' && typeof mod.apply !== 'function' && mod.default) mod = mod.default
  const pluginConfig = defaultConfig(mod, cfg ?? {})
  const context = makeContext(pluginConfig)
  if (isClass(mod)) {
    // A cordis Service or class plugin
    const instance = new mod(context, pluginConfig)
    if (mod.name) services.set(instance?.name || mod.name, instance)
    if (instance && typeof instance.start === 'function') await instance.start()
    return
  }
  const apply = typeof mod === 'function' ? mod : mod && mod.apply
  if (typeof apply !== 'function') throw new Error(`${label}: exports no apply(ctx, config) function`)
  await apply(context, pluginConfig)
}

// Rows to load: from the package's cordis.patch.yml (read by the server), else the package itself
const entries = JSON.parse(process.env.DSH_PLUGIN_ENTRIES || 'null') || [{ name: ownPackage.name, config }]
const loadErrors = []

async function load() {
  for (const entry of entries) {
    try {
      const file = resolveModule(entry.name)
      const imported = await import(pathToFileURL(file).href)
      await applyPlugin(imported, { ...(entry.config || {}), ...config }, entry.name)
    } catch (error) {
      loadErrors.push(`${entry.name}: ${error?.message || error}`)
      writeErr(`[load ${entry.name}]`, error?.stack || error)
    }
  }
  // inject callbacks whose services never appeared run anyway: a missing service
  // only fails where it is used
  await flushWaiting(true)
  if (loadErrors.length === entries.length) throw new Error(loadErrors.join('\n'))
}

async function skillsManifest() {
  const skills = []
  for (const provider of skillProviders) {
    try {
      for (const candidate of (await provider.list()) || []) {
        let content = candidate.content
        if (typeof content !== 'string' && typeof provider.get === 'function') {
          content = (await provider.get(candidate.name))?.content
        }
        const base = candidate.resourceBase && candidate.resourceBase.kind === 'directory' ? candidate.resourceBase.path : null
        skills.push({ name: String(candidate.name), description: String(candidate.description || ''), content: content || '', resource_dir: base })
      }
    } catch (error) {
      writeErr('[skills]', error?.stack || error)
    }
  }
  return skills
}

function readOnlyHint(def) {
  for (const value of [def.readOnly, def.isReadOnly, def.annotations?.readOnlyHint]) {
    if (typeof value === 'boolean') return value
    if (typeof value === 'function') { try { const v = value({}); if (typeof v === 'boolean') return v } catch { /* ignore */ } }
  }
  return null
}

function manifest() {
  return {
    tools: [...tools.values()].map((def) => ({
      name: def.name,
      description: typeof def.description === 'string' ? def.description : '',
      parameters: parameterSchema(def.parameters),
      timeout_ms: Number.isFinite(def.timeoutMs) ? def.timeoutMs : null,
      read_only: readOnlyHint(def),
    })),
    unsupported: [...unsupported].sort(),
    load_errors: loadErrors,
  }
}

// ---------------------------------------------------------------------------
// Calling a tool
// ---------------------------------------------------------------------------

function render(def, args, value) {
  try {
    if (def.output && typeof def.output.render === 'function') {
      const parts = def.output.render(args, value)
      if (Array.isArray(parts)) {
        const text = parts.map((p) => (p && p.type === 'text' ? p.text : p && p.type ? `[${p.type}]` : '')).filter(Boolean).join('\n')
        if (text) return text
      }
    }
  } catch (error) {
    writeErr('[render]', error?.message || error)
  }
  if (typeof value === 'string') return value
  return JSON.stringify(value, null, 2) ?? ''
}

const running = new Map()

async function call(id, name, args) {
  const def = tools.get(name)
  if (!def) return send({ id, ok: false, error: `no tool named ${name}` })
  const controller = new AbortController()
  running.set(id, controller)
  try {
    const exec = { signal: controller.signal, toolCallId: String(id), cwd: process.cwd(), workspace: process.cwd(), config }
    const value = await def.execute(args || {}, exec)
    send({ id, ok: true, text: render(def, args, value) })
  } catch (error) {
    send({ id, ok: false, error: error?.message || String(error) })
  } finally {
    running.delete(id)
  }
}

// ---------------------------------------------------------------------------

process.on('unhandledRejection', (error) => writeErr('[unhandledRejection]', error?.stack || error))

try {
  await load()
} catch (error) {
  send({ type: 'error', error: error?.stack || String(error) })
  process.exit(1)
}

const ready = { type: 'ready', ...manifest(), skills: await skillsManifest() }
send(ready)
if (probe) process.exit(0)

const lines = createInterface({ input: process.stdin })
lines.on('line', (line) => {
  let request
  try { request = JSON.parse(line) } catch { return }
  if (request.method === 'call') call(request.id, request.name, request.args)
  else if (request.method === 'cancel') running.get(request.target)?.abort()
})
lines.on('close', () => process.exit(0))
