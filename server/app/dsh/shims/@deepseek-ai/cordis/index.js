// Minimal stand-in for @deepseek-ai/cordis. A dsh plugin run by the Agno bridge
// gets its context from runner.mjs; these exports only let plugins that import
// cordis types or helpers load.

import Schema from '@deepseek-ai/schemastery'

export class Context {}

export class Service {
  constructor(ctx, name) {
    this.ctx = ctx
    this.name = name
    // Registers the service so other plugins of the package can use ctx[name]
    if (ctx && name) ctx[name] = this
  }
}

export function symbols() {
  return {}
}

export { Schema }
export default { Context, Service, Schema }
