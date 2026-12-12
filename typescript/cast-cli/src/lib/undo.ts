import * as childProcess from 'child_process'
import * as os from 'os'
import * as path from 'path'
import {resolveCastPythonRuntime} from './cast-python'

type PythonExec = (
  command: string,
  args: string[],
  options: childProcess.ExecFileSyncOptionsWithStringEncoding,
) => string

function defaultExec(
  command: string,
  args: string[],
  options: childProcess.ExecFileSyncOptionsWithStringEncoding,
): string {
  return childProcess.execFileSync(command, args, options)
}

let execPython: PythonExec = defaultExec

/**
 * Test hook. Node exposes `execFileSync` as a non-configurable binding,
 * so tests replace this wrapper instead of patching `child_process`.
 */
export function _setExecPythonForTests(impl: PythonExec | null): void {
  execPython = impl ?? defaultExec
}

/**
 * One entry in the change log (used by undo/redo).
 */
export interface ChangeRecord {
  id: number
  timestamp: string
  source: string
  message: string
}

/**
 * Dynamic undo/redo parameters arrive as JSON over stdin and are never
 * interpolated into Python source code or written to temp files.
 */
const UNDO_SCRIPT = `
import json, sys
sys.path.insert(0, sys.argv[1])
from cast.undo import can_undo, can_redo, undo, redo, get_undo_history, get_redo_stack

payload = json.loads(sys.stdin.read())
action = payload['action']

def serialize_records(records):
    return [
        {
            'id': r.id,
            'timestamp': str(r.timestamp),
            'source': r.source,
            'message': r.message,
        }
        for r in records
    ]

if action == 'can_undo':
    print('true' if can_undo(payload['agent_name']) else 'false')
elif action == 'can_redo':
    print('true' if can_redo(payload['agent_name']) else 'false')
elif action == 'undo':
    kwargs = {'steps': payload['steps']}
    if payload.get('message'):
        kwargs['message'] = payload['message']
    result = undo(payload['agent_name'], **kwargs)
    print(json.dumps(serialize_records(result)))
elif action == 'redo':
    kwargs = {'steps': payload['steps']}
    if payload.get('message'):
        kwargs['message'] = payload['message']
    result = redo(payload['agent_name'], **kwargs)
    print(json.dumps(serialize_records(result)))
elif action == 'history':
    result = get_undo_history(payload['agent_name'])
    print(json.dumps(serialize_records(result)))
elif action == 'redo_stack':
    result = get_redo_stack(payload['agent_name'])
    print(json.dumps(serialize_records(result)))
else:
    raise SystemExit('unknown undo action')
`.trim()

/**
 * Run the static undo dispatcher with Cast's interpreter and package tree.
 *
 * stderr is captured. The default execFileSync behavior copies a
 * traceback onto the terminal before the caller can turn the failure
 * into an error, which is how /undo painted over the TUI input line.
 */
function runUndoAction(payload: Record<string, unknown>): string {
  const runtime = resolveCastPythonRuntime()
  try {
    return execPython(runtime.command, ['-c', UNDO_SCRIPT, runtime.pythonPath], {
      cwd: os.homedir(),
      encoding: 'utf-8',
      input: JSON.stringify(payload),
      stdio: ['pipe', 'pipe', 'pipe'],
      env: pythonEnv(runtime.pythonPath),
    }).trim()
  } catch (error: unknown) {
    throw new Error(pythonFailureMessage(error))
  }
}

function pythonEnv(pythonPath: string): NodeJS.ProcessEnv {
  const env = {...process.env}
  env.PYTHONPATH = env.PYTHONPATH
    ? `${pythonPath}${path.delimiter}${env.PYTHONPATH}`
    : pythonPath
  return env
}

function pythonFailureMessage(error: unknown): string {
  const err = error as {stderr?: unknown; message?: unknown}
  const stderr = Buffer.isBuffer(err?.stderr)
    ? err.stderr.toString('utf8')
    : typeof err?.stderr === 'string'
      ? err.stderr
      : ''
  const lines = stderr.split('\n').map((line) => line.trim()).filter(Boolean)
  const exception = [...lines].reverse().find((line) => /(?:Error|Exception):/.test(line))
  if (exception) return exception
  if (lines.length > 0) return lines[lines.length - 1]
  const message = String(err?.message ?? error ?? '').trim()
  return message || 'Python failed'
}

function parseFlag(out: string, which: string): boolean {
  if (out === 'true') return true
  if (out === 'false') return false
  throw new Error(`Unexpected ${which} check output: ${out}`)
}

function recordsFromJson(out: string): ChangeRecord[] {
  return JSON.parse(out || '[]')
}

/**
 * Return true if the agent has at least one change to undo.
 * Python failures propagate. They are not reported as an empty log.
 */
export async function canUndo(agentName: string): Promise<boolean> {
  const out = runUndoAction({action: 'can_undo', agent_name: agentName})
  return parseFlag(out, 'undo')
}

/**
 * Return true if the agent has a non-empty redo stack.
 * Python failures propagate. They are not reported as an empty stack.
 */
export async function canRedo(agentName: string): Promise<boolean> {
  const out = runUndoAction({action: 'can_redo', agent_name: agentName})
  return parseFlag(out, 'redo')
}

/**
 * Undo the last `steps` changes for an agent. Returns the list of
 * undone entries, newest first.
 */
export async function undo(agentName: string, steps: number = 1, message?: string): Promise<ChangeRecord[]> {
  try {
    const out = runUndoAction({
      action: 'undo',
      agent_name: agentName,
      steps,
      message: message || null,
    })
    return recordsFromJson(out)
  } catch (error: unknown) {
    const detail = error instanceof Error ? error.message : String(error)
    throw new Error(`Undo failed: ${detail}`)
  }
}

/**
 * Redo the last `steps` previously-undone changes.
 */
export async function redo(agentName: string, steps: number = 1, message?: string): Promise<ChangeRecord[]> {
  try {
    const out = runUndoAction({
      action: 'redo',
      agent_name: agentName,
      steps,
      message: message || null,
    })
    return recordsFromJson(out)
  } catch (error: unknown) {
    const detail = error instanceof Error ? error.message : String(error)
    throw new Error(`Redo failed: ${detail}`)
  }
}

/**
 * Return the agent's change log (newest first).
 */
export async function getUndoHistory(agentName: string): Promise<ChangeRecord[]> {
  const out = runUndoAction({action: 'history', agent_name: agentName})
  return recordsFromJson(out)
}

/**
 * Return the agent's redo stack (oldest first).
 */
export async function getRedoStack(agentName: string): Promise<ChangeRecord[]> {
  const out = runUndoAction({action: 'redo_stack', agent_name: agentName})
  return recordsFromJson(out)
}
