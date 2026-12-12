import {Args, Command, Flags} from '@oclif/core'
import * as fs from 'fs'
import * as path from 'path'
import * as os from 'os'
import * as readline from 'readline'
import {db} from '../lib/sqlite'
import {keychain} from '../lib/keychain'
import {AGENT_NAME_PATTERN} from '../lib/agent-import'

/**
 * Validate `agentName` and resolve its directory strictly as a direct child of
 * `~/.cast/agents` (or `agentsDir`). Rejects traversal segments, path
 * separators, empty names, and any name outside `AGENT_NAME_PATTERN`.
 */
export function resolveSafeAgentDeletePath(
  agentName: string,
  agentsDir: string = path.join(os.homedir(), '.cast', 'agents'),
): string {
  if (!AGENT_NAME_PATTERN.test(agentName)) {
    throw new Error(
      `Invalid agent name '${agentName}'. Names must start with a letter or number and contain only letters, numbers, and hyphens.`,
    )
  }
  const root = path.resolve(agentsDir)
  const candidate = path.resolve(root, agentName)
  const relative = path.relative(root, candidate)
  if (
    !relative ||
    relative.startsWith('..') ||
    path.isAbsolute(relative) ||
    path.dirname(candidate) !== root ||
    path.basename(candidate) !== agentName
  ) {
    throw new Error(`Invalid agent name '${agentName}': resolved path escapes ${root}.`)
  }
  return candidate
}

export default class Delete extends Command {
  static description = 'Delete agent'

  static flags = {
    force: Flags.boolean({description: 'Force deletion without confirmation'}),
  }

  static args = {
    agent: Args.string({description: 'Agent name', required: true}),
  }

  private async confirm(message: string): Promise<boolean> {
    const rl = readline.createInterface({
      input: process.stdin,
      output: process.stdout,
    })

    return new Promise((resolve) => {
      rl.question(`${message} (y/N) `, (answer) => {
        rl.close()
        resolve(answer.trim().toLowerCase() === 'y')
      })
    })
  }

  async run(): Promise<void> {
    const {args, flags} = await this.parse(Delete)
    const agentName = args.agent
    let agentPath: string
    try {
      agentPath = resolveSafeAgentDeletePath(agentName)
    } catch (error: unknown) {
      const message = error instanceof Error ? error.message : String(error)
      this.error(message)
    }

    // Check if agent is deployed
    const deployment = db.getDeployment(agentName)
    if (deployment) {
      this.error(
        `Agent '${agentName}' is currently deployed to ${deployment.provider} (${deployment.deployment_url}).\n` +
        `Shut it down first before deleting:\n` +
        `  cast shutdown ${agentName}`
      )
    }

    // Handle missing agent gracefully
    if (!fs.existsSync(agentPath)) {
      // Check if it's only in the database
      const dbAgent = db.getAgent(agentName)
      if (dbAgent) {
        this.warn(`Agent directory not found, but '${agentName}' exists in the database.`)
        this.warn('Cleaning up database records...')
        db.deleteAgent(agentName)
        await this.reportTokenRemoval(agentName)
        this.log(`Agent '${agentName}' removed from database.`)
        return
      }

      this.log(`Agent '${agentName}' not found. Nothing to delete.`)
      return
    }

    // Show what will be deleted
    const itemsToDelete: string[] = []
    itemsToDelete.push(`Agent directory: ${agentPath}`)

    const dbAgent = db.getAgent(agentName)
    if (dbAgent) {
      itemsToDelete.push('Database records')
    }

    try {
      // Stay quiet here. The removal step below prints the one keychain line.
      const token = await keychain.getToken(agentName, {silent: true})
      if (token) {
        itemsToDelete.push('Auth token from keychain')
      }
    } catch {
      // Ignore keychain read errors
    }

    this.log('The following will be deleted:')
    for (const item of itemsToDelete) {
      this.log(`  - ${item}`)
    }
    this.log('')

    if (!flags.force) {
      const confirmed = await this.confirm(`Are you sure you want to delete agent '${agentName}'?`)
      if (!confirmed) {
        this.log('Deletion cancelled.')
        return
      }
    }

    this.log(`Deleting ${agentName}...`)

    // Delete agent directory (unlink symlinks without following targets)
    try {
      let isSymlink = false
      try {
        isSymlink = fs.lstatSync(agentPath).isSymbolicLink()
      } catch {
        isSymlink = false
      }
      if (isSymlink) {
        fs.unlinkSync(agentPath)
      } else {
        fs.rmSync(agentPath, {recursive: true, force: true})
      }
      this.log(`Removed agent directory: ${agentPath}`)
    } catch (error: any) {
      this.error(`Failed to remove agent directory: ${error.message}`)
    }

    // Remove from SQLite
    try {
      db.deleteAgent(agentName)
      this.log('Removed from database.')
    } catch (error: any) {
      this.warn('Failed to remove from database: ' + error.message)
    }

    await this.reportTokenRemoval(agentName)

    this.log(`Agent '${agentName}' deleted successfully.`)
  }

  /**
   * keytar throws when no secret service is running and returns false when
   * no token is stored. Only claim a removal when one actually happened.
   */
  private async reportTokenRemoval(agentName: string): Promise<void> {
    const outcome = await keychain.removeAgentToken(agentName)
    if (outcome.result === 'removed') {
      this.log(outcome.message ?? 'Removed token from keychain.')
      return
    }
    if (outcome.result === 'unavailable') {
      this.log('No keychain available. Nothing removed.')
      return
    }
    if (outcome.result === 'failed') {
      this.warn(`Failed to remove token from keychain: ${outcome.message || 'unknown error'}`)
    }
  }
}
