import {execFileSync, spawn, type ExecFileSyncOptionsWithStringEncoding} from 'child_process'
import * as os from 'os'
import * as path from 'path'
import {resolveCastPythonPath} from './cast-python.js'
import {getDb, type DbApi} from './db.js'
import {sessionMetaFromRow} from './session-topic.js'

/**
 * Lightweight session metadata. Mirrors the shape of the SQLite `sessions`
 * row.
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
 * Full session, including the message transcript.
 */
export interface SessionMessage {
  role: 'user' | 'agent'
  text: string
  ts: string
  ui_action?: Record<string, unknown> | null
}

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

type PythonExecSync = (
  command: string,
  args: string[],
  options: ExecFileSyncOptionsWithStringEncoding,
) => string

type PythonExecAsync = (
  command: string,
  args: string[],
  input: string,
  env: NodeJS.ProcessEnv,
) => Promise<string>

function defaultExecSync(
  command: string,
  args: string[],
  options: ExecFileSyncOptionsWithStringEncoding,
): string {
  return execFileSync(command, args, options)
}

function defaultExecAsync(
  command: string,
  args: string[],
  input: string,
  env: NodeJS.ProcessEnv,
): Promise<string> {
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, {
      cwd: os.homedir(),
      env,
      stdio: ['pipe', 'pipe', 'pipe'],
    })
    let stdout = ''
    let stderr = ''
    child.stdout.setEncoding('utf8')
    child.stderr.setEncoding('utf8')
    child.stdout.on('data', (chunk: string) => { stdout += chunk })
    child.stderr.on('data', (chunk: string) => { stderr += chunk })
    child.stdin.on('error', () => {
      // Child may exit before consuming stdin; close handler reports the error.
    })
    child.on('error', (err) => reject(err))
    child.on('close', (code) => {
      if (code === 0) resolve(stdout.trim())
      else reject(new Error(stderr.trim() || `Python exited with code ${String(code)}`))
    })
    child.stdin.end(input)
  })
}

let execPythonSync: PythonExecSync = defaultExecSync
let execPythonAsync: PythonExecAsync = defaultExecAsync

/**
 * Test hooks for verifying static Python invocation and stdin payloads.
 */
export function _setExecPythonForTests(impl: PythonExecSync | null): void {
  execPythonSync = impl ?? defaultExecSync
}

export function _setExecPythonAsyncForTests(impl: PythonExecAsync | null): void {
  execPythonAsync = impl ?? defaultExecAsync
}

/**
 * Dynamic session values and chat text arrive as JSON over stdin and are
 * never interpolated into Python source code or written to temp files.
 */
const SESSIONS_SCRIPT = `
import json, sys
sys.path.insert(0, sys.argv[1])
from cast.sessions import SessionStore

payload = json.loads(sys.stdin.read())
action = payload['action']
store = SessionStore()

if action == 'refresh_topic':
    store.refresh_topic(payload['session_id'])
elif action == 'get':
    sess = store.get(payload['identifier'])
    print('null' if sess is None else json.dumps(sess.to_json()))
elif action == 'create':
    sess = store.create(
        agent_name=payload['agent_name'],
        mode=payload['mode'],
        ui_mode=payload['ui_mode'],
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
elif action == 'end':
    store.end(payload['session_id'])
elif action == 'rename':
    sess = store.rename(payload['identifier'], payload['name'])
    print(json.dumps(sess.to_json()))
elif action == 'fork':
    sess = store.fork(payload['identifier'], name=payload.get('name'))
    print(json.dumps(sess.to_json()))
elif action == 'delete':
    store.delete(payload['identifier'])
else:
    raise SystemExit('unknown sessions action')
`.trim()

function pythonEnv(pyPath: string): NodeJS.ProcessEnv {
  const env = {...process.env}
  env.PYTHONPATH = env.PYTHONPATH
    ? `${pyPath}${path.delimiter}${env.PYTHONPATH}`
    : pyPath
  return env
}

/**
 * Run the static sessions dispatcher synchronously and return trimmed stdout.
 * Session storage imports `cast.sessions` from this checkout, not ~/.cast/python.
 */
function runSessionAction(payload: Record<string, unknown>): string {
  const pythonCmd = process.platform === 'win32' ? 'python' : 'python3'
  const pyPath = resolveCastPythonPath()
  // Pipe stderr. execFileSync otherwise writes the child's stderr to the
  // terminal before throwing, so a failed append paints a traceback over
  // the chat even though appendMessage treats that failure as non-fatal.
  return execPythonSync(pythonCmd, ['-c', SESSIONS_SCRIPT, pyPath], {
    cwd: os.homedir(),
    encoding: 'utf-8',
    input: JSON.stringify(payload),
    stdio: ['pipe', 'pipe', 'pipe'],
    env: pythonEnv(pyPath),
  }).trim()
}

function runSessionActionAsync(payload: Record<string, unknown>): Promise<string> {
  const pythonCmd = process.platform === 'win32' ? 'python' : 'python3'
  const pyPath = resolveCastPythonPath()
  return execPythonAsync(
    pythonCmd,
    ['-c', SESSIONS_SCRIPT, pyPath],
    JSON.stringify(payload),
    pythonEnv(pyPath),
  )
}

/**
 * Read the metadata index via the local DB so the TUI can list sessions
 * without shelling out to Python. Falls back to an empty list if the DB
 * isn't reachable.
 */
export async function listSessions(agentName?: string, limit: number = 50, includeEnded: boolean = true): Promise<SessionMeta[]> {
  const db = (await getDb()) as DbApi | null
  if (!db) return []
  const rows = db.listSessions(agentName, limit, includeEnded) as SessionMeta[]
  return rows.map((row) => sessionMetaFromRow(row))
}

/**
 * Ask Python to summarize one session, then re-read the index row.
 * A missing key or a failed call leaves the row unchanged.
 */
export async function refreshSessionTopic(sessionId: string): Promise<SessionMeta | null> {
  try {
    await runSessionActionAsync({
      action: 'refresh_topic',
      session_id: sessionId,
    })
  } catch {
    return null
  }
  try {
    const db = (await getDb()) as DbApi | null
    if (!db) return null
    const row = db.getSession(sessionId)
    if (!row) return null
    return sessionMetaFromRow(row)
  } catch {
    return null
  }
}

/**
 * Read the full session (including transcript) by shelling out to Python.
 * Used by `/session resume` to load the message history into the chat.
 */
export async function getSession(identifier: string): Promise<Session | null> {
  try {
    const out = runSessionAction({
      action: 'get',
      identifier,
    })
    return out === 'null' ? null : JSON.parse(out)
  } catch {
    return null
  }
}

/**
 * Create a new session via the Python wrapper. Used on first message in the
 * chat screen when no session has been created yet.
 */
export async function createSession(opts: {
  agentName: string
  mode?: string
  uiMode?: string
  name?: string | null
  agentVersionAtStart?: string | null
}): Promise<Session> {
  const out = runSessionAction({
    action: 'create',
    agent_name: opts.agentName,
    mode: opts.mode ?? 'build',
    ui_mode: opts.uiMode ?? 'dev',
    name: opts.name || null,
    agent_version_at_start: opts.agentVersionAtStart || null,
  })
  return JSON.parse(out)
}

/**
 * Append a message to an active session. Called on every chat turn.
 * Failures are non-fatal: the chat should still work if sessions break.
 */
export async function appendMessage(
  sessionId: string,
  role: 'user' | 'agent',
  text: string,
  uiAction?: Record<string, unknown> | null,
): Promise<void> {
  try {
    runSessionAction({
      action: 'append_message',
      session_id: sessionId,
      role,
      text,
      ui_action: uiAction ?? null,
    })
  } catch {
    // Best-effort: a failed session append must not break the chat.
  }
}

/**
 * Mark a session as ended. Called when the user quits the TUI or starts
 * a new session.
 */
export async function endSession(sessionId: string): Promise<void> {
  try {
    runSessionAction({
      action: 'end',
      session_id: sessionId,
    })
  } catch {
    // ignore
  }
}

/**
 * Rename a session by id.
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
 * Fork a session.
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
 * Delete a session.
 */
export async function deleteSession(identifier: string): Promise<void> {
  try {
    runSessionAction({
      action: 'delete',
      identifier,
    })
  } catch {
    // ignore
  }
}
