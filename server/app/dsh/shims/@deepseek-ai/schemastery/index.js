// Minimal stand-in for @deepseek-ai/schemastery: enough to declare a plugin's
// Config and read its defaults. Calling a schema with a value returns the value
// with defaults filled in; no validation is done.

function node(resolveValue, initialDefault) {
  let fallback = initialDefault
  const schema = (value) => resolveValue(value === undefined || value === null ? fallback : value)
  const own = {
    default: (value) => { fallback = value; return proxy },
    simplify: (value) => value,
    '~standard': { version: 1, vendor: 'agno-shim', validate: (value) => ({ value: schema(value) }) },
  }
  // Every other method (description, role, hidden, volatile, ...) only annotates: return the schema
  const proxy = new Proxy(schema, {
    get(target, prop) {
      if (prop in own) return own[prop]
      if (prop === 'then' || typeof prop === 'symbol') return target[prop]
      if (prop in Function.prototype) return target[prop]
      return () => proxy
    },
  })
  return proxy
}

const plain = (fallback) => node((value) => value, fallback)

function object(fields = {}) {
  return node((value) => {
    const out = { ...(value && typeof value === 'object' ? value : {}) }
    for (const [key, child] of Object.entries(fields)) {
      out[key] = typeof child === 'function' ? child(out[key]) : out[key]
    }
    return out
  }, {})
}

function intersect(list = []) {
  return node((value) => list.reduce((acc, child) => (typeof child === 'function' ? { ...acc, ...child(acc) } : acc), value || {}), {})
}

function union(list = []) {
  const first = list.find((item) => typeof item !== 'function')
  return plain(first)
}

const Schema = Object.assign((value) => plain(value), {
  string: () => plain(undefined),
  number: () => plain(undefined),
  natural: () => plain(undefined),
  percent: () => plain(undefined),
  boolean: () => plain(undefined),
  date: () => plain(undefined),
  any: () => plain(undefined),
  never: () => plain(undefined),
  const: (value) => plain(value),
  array: () => plain([]),
  tuple: () => plain([]),
  dict: () => plain({}),
  bitset: () => plain(0),
  function: () => plain(undefined),
  is: () => plain(undefined),
  transform: (inner) => (typeof inner === 'function' ? inner : plain(undefined)),
  object,
  intersect,
  union,
})

export { Schema }
export default Schema
