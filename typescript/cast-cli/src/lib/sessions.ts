import {execFileSync} from 'child_process'
import type {ExecFileSyncOptionsWithStringEncoding} from 'child_process'
import * as os from 'os'
import * as path from 'path'
import {resolveCastPythonPath} from './cast-python'

/**
 * Metadata for a session, as stored in the SQLite index.
 */
export interface SessionMeta {
  id: string
  name: string | null
  agent_name: string
  mode: string | null
  ui_mode: string | null
  created_at: string
  updated_at: string
  ended_at: string | null
  message_count: number
  parent_session_id: string | null
  first_user_message: string | null
  last_user_message: string | null
  topic?: string | null
  topic_message_count?: number | null
  json_path: string
}

/**
 * One transcript message inside a session.
 */
export interface SessionMessage {
  role: 'user' | 'agent'
  text: string
  ts: string
  ui_action?: Record<string, unknown> | null
}

/**
 * Full session content, as stored in the JSON file.
 */
export interface Session {
  id: string
  name: string | null
  agent_name: string
  agent_version_at_start: string | null
  created_at: string
  updated_at: string
  ended_at: string | null
  mode: string
  ui_mode: string
  messages: SessionMessage[]
  files_in_context: string[]
  parent_session_id: string | null
  tags: string[]
  topic?: string | null
  topic_message_count?: number | null
}

type PythonExec = (
  command: string,
  args: string[],
  options: ExecFileSyncOptionsWithStringEncoding,
) => string

function defaultExec(
  command: string,
  args: string[],
  options: ExecFileSyncOptionsWithStringEncoding,
): string {
  return execFileSync(command, args, options)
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
 * Dynamic values arrive as JSON over stdin and are never interpolated into
 * Python source code or written to temporary files.
 */
const SESSIONS_SCRIPT = `
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from cast.sessions import SessionStore

payload = json.loads(sys.stdin.read())
action = payload['action']
store = SessionStore()

if action == 'create':
    sess = store.create(
        agent_name=payload['agent_name'],
        mode=payload['mode'],
        ui_mode=payload['ui_mode'],
        parent_session_id=payload.get('parent_session_id'),
        name=payload.get('name'),
        agent_version_at_start=payload.get('agent_version_at_start'),
    )
    print(json.dumps(sess.to_json()))
elif action == 'append_message':
    store.append_message(
        session_id=payload['session_id'],
        role=payload['role'],
        text=payload['text'],
        ui_action=payload.get('ui_action'),
    )
    sess = store.get(payload['session_id'])
    print(json.dumps(sess.to_json() if sess else {}))
elif action == 'get':
    sess = store.get(payload['identifier'])
    print('null' if sess is None else json.dumps(sess.to_json()))
elif action == 'get_meta':
    meta = store._resolve_meta(payload['identifier'])
    print('null' if meta is None else json.dumps(meta.to_db_row()))
elif action == 'list':
    kwargs = {
        'limit': payload['limit'],
        'include_ended': payload['include_ended'],
    }
    if payload.get('agent_name'):
        kwargs['agent_name'] = payload['agent_name']
    metas = store.list(**kwargs)
    print(json.dumps([m.to_db_row() for m in metas]))
elif action == 'rename':
    sess = store.rename(payload['identifier'], payload['name'])
    print(json.dumps(sess.to_json()))
elif action == 'fork':
    sess = store.fork(payload['identifier'], name=payload.get('name'))
    print(json.dumps(sess.to_json()))
elif action == 'end':
    store.end(payload['identifier'])
elif action == 'delete':
    store.delete(payload['identifier'])
elif action == 'export':
    out = store.export(payload['identifier'], Path(payload['out_path']))
    print(str(out))
elif action == 'import':
    sess = store.import_(Path(payload['in_path']), new_id=bool(payload['new_id']))
    print(json.dumps(sess.to_json()))
elif action == 'prune':
    print(store.prune(payload['older_than_days']))
elif action == 'delete_for_agent':
    print(store.delete_for_agent(payload['agent_name']))
else:
    raise SystemExit('unknown sessions action')
`.trim()

function pythonEnv(pythonPath: string): NodeJS.ProcessEnv {
  const env = {...process.env}
  env.PYTHONPATH = env.PYTHONPATH
    ? `${pythonPath}${path.delimiter}${env.PYTHONPATH}`
    : pythonPath
  return env
}

/**
 * Run a static Python sessions dispatcher with JSON parameters on stdin
 * and return trimmed stdout.
 */
function runSessionAction(payload: Record<string, unknown>): string {
  const pythonCmd = process.platform === 'win32' ? 'python' : 'python3'
  const pythonPath = resolveCastPythonPath()
  // Pipe stderr. The *Sync default copies the child's stderr to this
  // process before throwing, which paints a traceback over the terminal
  // even when the caller handles the failure.
  return execPython(pythonCmd, ['-c', SESSIONS_SCRIPT, pythonPath], {
    cwd: os.homedir(),
    encoding: 'utf-8',
    input: JSON.stringify(payload),
    stdio: ['pipe', 'pipe', 'pipe'],
    env: pythonEnv(pythonPath),
  }).trim()
}

/**
 * Create a new session and return the full Session object.
 */
export async function createSession(opts: {
  agentName: string
  mode?: string
  uiMode?: string
  parentSessionId?: string | null
  name?: string | null
  agentVersionAtStart?: string | null
}): Promise<Session> {
  const out = runSessionAction({
    action: 'create',
    agent_name: opts.agentName,
    mode: opts.mode ?? 'build',
    ui_mode: opts.uiMode ?? 'dev',
    parent_session_id: opts.parentSessionId || null,
    name: opts.name || null,
    agent_version_at_start: opts.agentVersionAtStart || null,
  })
  return JSON.parse(out)
}

/**
 * Append a message to a session and return the updated Session.
 */
export async function appendMessage(opts: {
  sessionId: string
  role: 'user' | 'agent'
  text: string
  uiAction?: Record<string, unknown> | null
}): Promise<Session> {
  const out = runSessionAction({
    action: 'append_message',
    session_id: opts.sessionId,
    role: opts.role,
    text: opts.text,
    ui_action: opts.uiAction ?? null,
  })
  return JSON.parse(out)
}

/**
 * Look up a session by id or by name.
 */
export async function getSession(identifier: string): Promise<Session | null> {
  const out = runSessionAction({
    action: 'get',
    identifier,
  })
  return out === 'null' ? null : JSON.parse(out)
}

/**
 * Look up just the metadata for a session.
 */
export async function getSessionMeta(identifier: string): Promise<SessionMeta | null> {
  const out = runSessionAction({
    action: 'get_meta',
    identifier,
  })
  return out === 'null' ? null : JSON.parse(out)
}

/**
 * List sessions, most-recent first.
 */
export async function listSessions(opts: {
  agentName?: string
  limit?: number
  includeEnded?: boolean
} = {}): Promise<SessionMeta[]> {
  const out = runSessionAction({
    action: 'list',
    agent_name: opts.agentName || null,
    limit: opts.limit ?? 50,
    include_ended: opts.includeEnded !== false,
  })
  return JSON.parse(out || '[]')
}

/**
 * Rename a session.
 */
export async function renameSession(identifier: string, name: string): Promise<Session> {
  const out = runSessionAction({
    action: 'rename',
    identifier,
    name,
  })
  return JSON.parse(out)
}

/**
 * Fork a session into a new one.
 */
export async function forkSession(identifier: string, name?: string | null): Promise<Session> {
  const out = runSessionAction({
    action: 'fork',
    identifier,
    name: name || null,
  })
  return JSON.parse(out)
}

/**
 * Mark a session as ended.
 */
export async function endSession(identifier: string): Promise<void> {
  runSessionAction({
    action: 'end',
    identifier,
  })
}

/**
 * Delete a session (and its JSON file).
 */
export async function deleteSession(identifier: string): Promise<void> {
  runSessionAction({
    action: 'delete',
    identifier,
  })
}

/**
 * Export a session to a JSON file. Returns the absolute output path.
 */
export async function exportSession(identifier: string, outPath: string): Promise<string> {
  return runSessionAction({
    action: 'export',
    identifier,
    out_path: outPath,
  })
}

/**
 * Import a session JSON file. Returns the imported session.
 */
export async function importSession(inPath: string, newId: boolean = true): Promise<Session> {
  const out = runSessionAction({
    action: 'import',
    in_path: inPath,
    new_id: newId,
  })
  return JSON.parse(out)
}

/**
 * Delete sessions that have ended and are older than the cutoff.
 * Returns the number deleted.
 */
export async function pruneSessions(olderThanDays: number = 30): Promise<number> {
  const out = runSessionAction({
    action: 'prune',
    older_than_days: olderThanDays,
  })
  return parseInt(out || '0', 10)
}

/**
 * Delete all sessions for an agent. Returns the number deleted.
 */
export async function deleteSessionsForAgent(agentName: string): Promise<number> {
  const out = runSessionAction({
    action: 'delete_for_agent',
    agent_name: agentName,
  })
  return parseInt(out || '0', 10)
}
