import {expect} from 'chai'
import * as fs from 'fs'
import * as os from 'os'
import * as path from 'path'
import * as vm from 'vm'
import ts from 'typescript'
import * as cliSessions from '../../../../typescript/cast-cli/src/lib/sessions'
import * as cliReleases from '../../../../typescript/cast-cli/src/lib/releases'
import * as cliUndo from '../../../../typescript/cast-cli/src/lib/undo'

const REPO = path.resolve(__dirname, '../../../..')

function loadTuiSessions(): any {
  const cache = new Map<string, any>()

  function resolveLocal(fromFile: string, spec: string): string {
    const base = path.resolve(path.dirname(fromFile), spec)
    const swapped = base.endsWith('.js') ? base.slice(0, -3) + '.ts' : base
    if (fs.existsSync(swapped)) return swapped
    if (fs.existsSync(base + '.ts')) return base + '.ts'
    if (fs.existsSync(base)) return base
    throw new Error(`Cannot resolve ${spec} from ${fromFile}`)
  }

  function load(file: string): any {
    const cached = cache.get(file)
    if (cached) return cached
    const source = fs.readFileSync(file, 'utf8')
    const js = ts.transpileModule(source, {
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
        esModuleInterop: true,
      },
    }).outputText
    const mod = {exports: {} as any}
    const localRequire = (id: string) => {
      if (id === './db.js') return {getDb: async () => null}
      if (id.startsWith('.')) return load(resolveLocal(file, id))
      return require(id)
    }
    const sandbox: any = {
      exports: mod.exports,
      module: mod,
      require: localRequire,
      console,
      process,
      Buffer,
      __dirname: path.dirname(file),
      __filename: file,
    }
    vm.createContext(sandbox)
    vm.runInContext(js, sandbox)
    cache.set(file, mod.exports)
    return mod.exports
  }

  return load(path.join(REPO, 'typescript/cast-tui/src/lib/sessions.ts'))
}

describe('Python bridge injection & temp-file hardening', () => {
  const hostile = `evil\\' + __import__('os').system('echo pwned') + '\\n#`

  afterEach(() => {
    cliSessions._setExecPythonForTests(null)
    cliReleases._setExecPythonForTests(null)
    cliUndo._setExecPythonForTests(null)
  })

  it('passes CLI session inputs via stdin JSON with a static -c script', async () => {
    let seenArgs: string[] = []
    let seenInput = ''
    cliSessions._setExecPythonForTests((_cmd, args, options) => {
      seenArgs = args
      seenInput = String(options.input ?? '')
      return JSON.stringify({
        id: 'sess-1',
        name: hostile,
        agent_name: hostile,
        agent_version_at_start: null,
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
        ended_at: null,
        mode: 'build',
        ui_mode: 'dev',
        messages: [],
        files_in_context: [],
        parent_session_id: null,
        tags: [],
      })
    })

    await cliSessions.appendMessage({
      sessionId: hostile,
      role: 'user',
      text: hostile,
      uiAction: {ok: true, nested: false, empty: null},
    })

    expect(seenArgs[0]).to.equal('-c')
    expect(seenArgs[1]).to.not.include(hostile)
    expect(seenArgs[1]).to.not.include('evil')
    expect(JSON.parse(seenInput)).to.deep.equal({
      action: 'append_message',
      session_id: hostile,
      role: 'user',
      text: hostile,
      ui_action: {ok: true, nested: false, empty: null},
    })
  })

  it('passes CLI release inputs via stdin JSON with a static -c script', async () => {
    let seenArgs: string[] = []
    let seenInput = ''
    cliReleases._setExecPythonForTests((_cmd, args, options) => {
      seenArgs = args
      seenInput = String(options.input ?? '')
      return 'false'
    })

    const valid = await cliReleases.validateSemver(hostile)
    expect(valid).to.equal(false)
    expect(seenArgs[0]).to.equal('-c')
    expect(seenArgs[1]).to.not.include(hostile)
    expect(seenArgs[1]).to.not.include('evil')
    expect(JSON.parse(seenInput)).to.deep.equal({
      action: 'validate_semver',
      version: hostile,
    })
  })

  it('passes CLI undo inputs via stdin JSON with a static -c script', async () => {
    let seenArgs: string[] = []
    let seenInput = ''
    cliUndo._setExecPythonForTests((_cmd, args, options) => {
      seenArgs = args
      seenInput = String(options.input ?? '')
      return '[]'
    })

    const result = await cliUndo.undo(hostile, 2, hostile)
    expect(result).to.deep.equal([])
    expect(seenArgs[0]).to.equal('-c')
    expect(seenArgs[1]).to.not.include(hostile)
    expect(seenArgs[1]).to.not.include('evil')
    expect(JSON.parse(seenInput)).to.deep.equal({
      action: 'undo',
      agent_name: hostile,
      steps: 2,
      message: hostile,
    })
  })

  it('passes TUI session sync and async inputs via stdin JSON with a static -c script', async () => {
    const tuiSessions = loadTuiSessions()
    let syncArgs: string[] = []
    let syncInput = ''
    let asyncArgs: string[] = []
    let asyncInput = ''

    tuiSessions._setExecPythonForTests((_cmd: string, args: string[], options: {input?: unknown}) => {
      syncArgs = args
      syncInput = String(options.input ?? '')
      return ''
    })
    tuiSessions._setExecPythonAsyncForTests(async (_cmd: string, args: string[], input: string) => {
      asyncArgs = args
      asyncInput = input
      return ''
    })

    try {
      await tuiSessions.appendMessage(hostile, 'agent', hostile, {ok: true, extra: null})
      expect(syncArgs[0]).to.equal('-c')
      expect(syncArgs[1]).to.not.include(hostile)
      expect(JSON.parse(syncInput)).to.deep.equal({
        action: 'append_message',
        session_id: hostile,
        role: 'agent',
        text: hostile,
        ui_action: {ok: true, extra: null},
      })

      await tuiSessions.refreshSessionTopic(hostile)
      expect(asyncArgs[0]).to.equal('-c')
      expect(asyncArgs[1]).to.not.include(hostile)
      expect(JSON.parse(asyncInput)).to.deep.equal({
        action: 'refresh_topic',
        session_id: hostile,
      })
    } finally {
      tuiSessions._setExecPythonForTests(null)
      tuiSessions._setExecPythonAsyncForTests(null)
    }
  })

  it('does not generate temp python files in os.tmpdir() across bridge modules', () => {
    const files = [
      'typescript/cast-cli/src/lib/sessions.ts',
      'typescript/cast-cli/src/lib/releases.ts',
      'typescript/cast-cli/src/lib/undo.ts',
      'typescript/cast-tui/src/lib/sessions.ts',
    ]
    for (const rel of files) {
      const text = fs.readFileSync(path.join(REPO, rel), 'utf8')
      expect(text, rel).to.not.include('os.tmpdir()')
      expect(text, rel).to.not.include('writeFileSync')
    }
  })

  it('executes validateSemver safely against Python with hostile input', async () => {
    const marker = path.join(os.tmpdir(), `cast-bridge-inj-${Date.now()}`)
    const payload = `1.0.0') or __import__('pathlib').Path(${JSON.stringify(marker)}).write_text('x') or ('`
    const valid = await cliReleases.validateSemver(payload)
    expect(valid).to.equal(false)
    expect(fs.existsSync(marker)).to.equal(false)
  })
})
