import {execFileSync} from 'child_process'
import type {ExecFileSyncOptionsWithStringEncoding} from 'child_process'
import * as os from 'os'
import * as path from 'path'
import {db} from './sqlite'
import {resolveCastPythonRuntime, type CastPythonRuntime} from './cast-python'

export interface ReleaseInfo {
  version: string
  change_number: number
  message: string
  changelog: string
  created_at: string
  tarball_path: string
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
let runtimeOverride: CastPythonRuntime | null = null

/**
 * Test hooks. Node exposes `execFileSync` as a non-configurable binding,
 * so tests replace this wrapper instead of patching `child_process`.
 */
export function _setExecPythonForTests(impl: PythonExec | null): void {
  execPython = impl ?? defaultExec
}

export function _setPythonRuntimeForTests(runtime: CastPythonRuntime | null): void {
  runtimeOverride = runtime
}

/**
 * Interpreter and package directory for cast.releases.
 *
 * Prefer the checkout virtualenv (python/.venv). System python3 often has
 * no PyYAML, and create_release needs it to bump agent.yaml. System
 * python3 is only the fallback when that virtualenv has not been created.
 * The package directory stays on this checkout so a stale ~/.cast/python
 * copy is not the one that writes the release.
 */
function currentRuntime(): CastPythonRuntime {
  return runtimeOverride ?? resolveCastPythonRuntime()
}

/**
 * Dynamic release parameters arrive as JSON over stdin and are never
 * interpolated into Python source code or written to temp files.
 */
const RELEASES_SCRIPT = `
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])

payload = json.loads(sys.stdin.read())
action = payload['action']

def serialize_release(r):
    return {
        'version': r.version,
        'change_number': r.change_number,
        'message': r.message,
        'changelog': r.changelog,
        'created_at': r.created_at,
        'tarball_path': str(r.tarball_path),
    }

if action == 'create':
    from cast.releases import create_release
    result = create_release(payload['agent_name'], payload['version'], payload['message'])
    print(json.dumps(serialize_release(result)))
elif action == 'list':
    from cast.releases import list_releases
    results = list_releases(payload['agent_name'])
    print(json.dumps([serialize_release(r) for r in results]))
elif action == 'get':
    from cast.releases import get_release
    result = get_release(payload['agent_name'], payload['version'])
    print('null' if result is None else json.dumps(serialize_release(result)))
elif action == 'current':
    from cast.releases import get_current_release
    result = get_current_release(payload['agent_name'])
    print(result if result is not None else 'null')
elif action == 'suggest':
    from cast.releases import suggest_version
    result = suggest_version(payload['agent_name'])
    print(json.dumps(result))
elif action == 'validate_semver':
    from cast.releases import validate_semver
    result = validate_semver(payload['version'])
    print('true' if result else 'false')
elif action == 'extract':
    from cast.releases import extract_release
    extract_release(payload['agent_name'], payload['version'], Path(payload['target_dir']))
else:
    raise SystemExit('unknown releases action')
`.trim()

function pythonEnv(pythonPath: string): NodeJS.ProcessEnv {
  const env = {...process.env}
  env.PYTHONPATH = env.PYTHONPATH
    ? `${pythonPath}${path.delimiter}${env.PYTHONPATH}`
    : pythonPath
  return env
}

function pythonFailureMessage(error: unknown): string {
  const err = error as {message?: unknown}
  const lines = stderrText(error).split('\n').map((line) => line.trim()).filter(Boolean)
  const exception = [...lines].reverse().find((line) => /(?:Error|Exception):/.test(line))
  if (exception) return exception
  if (lines.length > 0) return lines[lines.length - 1]
  const message = String(err?.message ?? error ?? '').trim()
  return message || 'Python failed'
}

function recordReleaseIfAbsent(agentName: string, release: ReleaseInfo): void {
  // Python create_release is the writer. This only fills a row when that
  // module is an older copy, and it does not replace a stored row.
  if (db.getRelease(agentName, release.version)) return
  db.createRelease(
    agentName,
    release.version,
    release.change_number,
    release.message || '',
    release.changelog || '',
    release.tarball_path || '',
  )
}

function stderrText(error: unknown): string {
  const stderr = (error as {stderr?: unknown}).stderr
  if (typeof stderr === 'string') return stderr
  if (Buffer.isBuffer(stderr)) return stderr.toString('utf8')
  return ''
}

function pythonValueError(error: unknown): string | null {
  // create_release raises ValueError for a backwards version. Surface
  // that sentence instead of the traceback from the temp script.
  const line = stderrText(error)
    .split('\n')
    .map(part => part.trim())
    .reverse()
    .find(part => part.startsWith('ValueError:'))
  if (!line) return null
  const message = line.slice('ValueError:'.length).trim()
  return message || null
}

function runReleaseAction(payload: Record<string, unknown>): string {
  const runtime = currentRuntime()
  try {
    const result = execPython(runtime.command, ['-c', RELEASES_SCRIPT, runtime.pythonPath], {
      cwd: os.homedir(),
      encoding: 'utf-8',
      input: JSON.stringify(payload),
      // Capture stderr so a rejected release can show the ValueError
      // sentence instead of painting the traceback on the terminal.
      stdio: ['pipe', 'pipe', 'pipe'],
      env: pythonEnv(runtime.pythonPath),
    }).trim()
    return result
  } catch (error: unknown) {
    const valueError = pythonValueError(error)
    if (valueError) throw new Error(valueError)
    throw new Error(pythonFailureMessage(error))
  }
}

export async function createRelease(agentName: string, version: string, message: string = ''): Promise<ReleaseInfo> {
  let output: string
  try {
    output = runReleaseAction({
      action: 'create',
      agent_name: agentName,
      version,
      message,
    })
  } catch (error) {
    const valueMessage = pythonValueError(error)
    if (valueMessage) throw new Error(valueMessage)
    throw error
  }
  const release = JSON.parse(output) as ReleaseInfo
  recordReleaseIfAbsent(agentName, release)
  return release
}

export async function listReleases(agentName: string): Promise<ReleaseInfo[]> {
  try {
    const output = runReleaseAction({
      action: 'list',
      agent_name: agentName,
    })
    return JSON.parse(output || '[]')
  } catch {
    return []
  }
}

export async function getRelease(agentName: string, version: string): Promise<ReleaseInfo | null> {
  try {
    const output = runReleaseAction({
      action: 'get',
      agent_name: agentName,
      version,
    })
    return output === 'null' ? null : JSON.parse(output)
  } catch {
    return null
  }
}

export type CurrentReleaseLookup =
  | {ok: true; version: string | null}
  | {ok: false; error: string}

/**
 * Read releases.json `current`. `ok: true` and a null version means the
 * file has no current release. `ok: false` means the Python call failed
 * (missing venv or dependencies). Those are different outcomes.
 */
export async function lookupCurrentRelease(agentName: string): Promise<CurrentReleaseLookup> {
  try {
    const output = runReleaseAction({
      action: 'current',
      agent_name: agentName,
    })
    return {ok: true, version: output === 'null' ? null : output}
  } catch (error: unknown) {
    const message = error instanceof Error ? error.message.trim() : String(error ?? '').trim()
    return {ok: false, error: message}
  }
}

export async function getCurrentRelease(agentName: string): Promise<string | null> {
  // Upgrade and other callers still collapse a failed read to "no release".
  // Deploy uses lookupCurrentRelease so its warning can say which one happened.
  const lookup = await lookupCurrentRelease(agentName)
  return lookup.ok ? lookup.version : null
}

export async function suggestVersion(agentName: string): Promise<{patch: string; minor: string; major: string; breaking?: boolean}> {
  try {
    const output = runReleaseAction({
      action: 'suggest',
      agent_name: agentName,
    })
    return JSON.parse(output)
  } catch {
    return {patch: '0.1.0', minor: '0.1.0', major: '1.0.0'}
  }
}

export async function validateSemver(version: string): Promise<boolean> {
  try {
    const output = runReleaseAction({
      action: 'validate_semver',
      version,
    })
    return output === 'true'
  } catch {
    return false
  }
}

export async function extractRelease(agentName: string, version: string, targetDir: string): Promise<void> {
  // Python extract_release writes the snapshot over targetDir and removes
  // project files that are not in it. .castignore paths, .cast/, and .git/ stay.
  try {
    runReleaseAction({
      action: 'extract',
      agent_name: agentName,
      version,
      target_dir: targetDir,
    })
  } catch (error: unknown) {
    const err = error as {stderr?: Buffer | string; message?: string}
    const stderr = Buffer.isBuffer(err.stderr) ? err.stderr.toString('utf8') : String(err.stderr || '')
    const line = stderr.trim().split('\n').filter(Boolean).pop()
    throw new Error(line || err.message || `Failed to extract release ${version}`)
  }
}