// Minimal stand-in for @deepseek-ai/dsh-tools. defineTool keeps the definition as
// it is: runner.mjs turns its parameter map into JSON Schema and renders output.

class HarnessError extends Error {
  constructor(message, code) {
    super(message)
    this.code = code
  }
}

export class ToolArgsError extends HarnessError {}
export class ToolOutputError extends HarnessError {}
export class ToolNotFoundError extends HarnessError {}
export class ToolContextUnavailableError extends HarnessError {}
export class HostUnavailableError extends HarnessError {}
export class HostUnsupportedError extends HarnessError {}
export class JsonSchemaError extends HarnessError {}

export const TOOL_ABORTED = 'TOOL_ABORTED'
export const RUN_CODE_NAME = 'run_code'

export function defineTool(options) {
  if (!options || typeof options.execute !== 'function') throw new Error('defineTool: execute is required')
  return { ...options }
}

export const isPlainJsonRecord = (value) => !!value && typeof value === 'object' && !Array.isArray(value)
export const isJsonSchemaRecord = isPlainJsonRecord
export const isPlainJsonArray = Array.isArray
export const validateArgs = () => []
export const validateJsonSchemaValue = () => []
export const assertSupportedJsonSchema = () => {}
export const assertObjectJsonSchema = () => {}

export default { defineTool }
