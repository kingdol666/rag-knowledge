/**
 * Tree File System Service
 * Manages the tree-file-system metadata, disk operations, and KB YAML sync
 */

import { join, dirname, basename, extname, resolve, relative, isAbsolute } from 'path'
import { mkdir, writeFile, readFile, unlink, rmdir, rm, readdir, stat, rename, cp } from 'fs/promises'
import { existsSync } from 'fs'
import { v4 as uuidv4 } from 'uuid'
import { createHash } from 'crypto'
import { isDeepStrictEqual } from 'util'
import type {
  BaseNode,
  FolderNode,
  FileNode,
  CreateFolderRequest,
  CreateFileRequest,
  UpdateFolderRequest,
  UpdateFileRequest,
  FolderResponse,
  FileResponse,
  TreeNodeResponse,
  DeleteResponse
} from '~/types/tree-file-system'
import { KnowledgeBaseYamlService } from './knowledge-base-yaml-service'
import { getDynamicBackendUrl } from '~/server/utils/dynamic-config'
import { fetchBackendWithAuth } from '~/server/utils/backend-service-auth'
import { writeJsonAtomic } from '~/server/utils/atomic-write'
import { withTreeLock } from '~/server/utils/kb-mutex'
import { assertSafeFilename } from '~/server/utils/safe-filename'

const METADATA_FILE = '.tree-fs.json'

interface FileSystemMetadata {
  folders: FolderResponse[]
  files: FileResponse[]
}

/**
 * A successful updateFile response carries an explicit persistence receipt.
 * The extra field is additive for existing callers, while save-parsed-files
 * can refuse to claim success from a merely-shaped FileResponse.
 */
export interface FilePersistenceStatus {
  tree: true
  yaml: true
}

export type PersistedFileResponse = FileResponse & {
  persistence: FilePersistenceStatus
}

/** Raised when a file update cannot prove YAML and tree metadata were saved. */
export class MetadataPersistenceError extends Error {
  readonly code = 'METADATA_PERSISTENCE_FAILED'
  readonly phase: 'yaml' | 'tree' | 'verification'
  override readonly cause?: unknown
  override readonly name = 'MetadataPersistenceError'

  constructor(message: string, phase: 'yaml' | 'tree' | 'verification', cause?: unknown) {
    super(message)
    this.phase = phase
    this.cause = cause
  }
}

function persistedValue(value: unknown): unknown {
  return value === undefined ? undefined : JSON.parse(JSON.stringify(value))
}

function samePersistedValue(a: unknown, b: unknown): boolean {
  return isDeepStrictEqual(persistedValue(a), persistedValue(b))
}

async function ensureDirectory(dirPath: string): Promise<void> {
  try {
    await mkdir(dirPath, { recursive: true })
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'EEXIST') {
      throw error
    }
  }
}

// Validated backend fetch — the backend URL is env/config driven, so every
// egress is checked to be http(s) and anchored to the configured host before
// the request fires (SSRF guard; backend is a local loopback service).
function resolveBackendUrl(raw?: string): string {
  const url = new URL(raw || 'http://localhost:8765')
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error(`Blocked backend URL scheme: ${url.protocol}`)
  }
  return url.origin
}
/**
 * Service-token resolution lives in the shared backend-service-auth helper:
 * raw `fetch` bypasses the Nitro `$fetch` auth plugin, so without an explicit
 * header every cleanup/index call here is 401 when backend auth is enabled —
 * observed live 2026-12-12: document-delete vector/graph cleanup silently
 * 401'd while the KB-level `$fetch` cascade succeeded.
 */
async function backendFetch(backendUrl: string, path: string, init?: RequestInit): Promise<Response> {
  const base = resolveBackendUrl(backendUrl)
  if (!path.startsWith('/') || /[\u000d\u000a\u0000]/.test(path)) {
    throw new Error(`Invalid backend path: ${path}`)
  }
  return fetchBackendWithAuth(`${base}${path}`, init)
}

export class TreeFileSystemService {
  private basePath: string
  private metadataPath: string
  private metadata: FileSystemMetadata
  private yamlService: KnowledgeBaseYamlService
  /**
   * Write-after-invalidation cache flag.
   * - true: memory may be stale (initial startup / external changes), must reload before next read/write;
   * - false: memory is fresh (just loaded or after mutate+save), use directly.
   *
   * Fixes bug: Originally each request unconditionally called reloadMetadata(),
   * which caused concurrent writes to lose updates (late reload overwrote memory
   * changes from the previous request). With "dirty flag + lock visibility",
   * write operations complete mutate->save inside withTreeLock, memory is always
   * authoritative, and reads no longer blindly reload from disk.
   */
  private _dirty = true

  constructor(basePath: string) {
    this.basePath = basePath
    this.metadataPath = join(basePath, METADATA_FILE)
    this.metadata = { folders: [], files: [] }
    this.yamlService = new KnowledgeBaseYamlService(basePath)
  }

  async initialize(): Promise<void> {
    await ensureDirectory(this.basePath)
    await this.reloadMetadata()
  }

  /**
   * Only reload from disk when _dirty (executed inside withTreeLock).
   * When _dirty=false, this is a fast no-op that uses the in-memory cache —
   * avoids per-request disk reloads that could lose updates.
   */
  async reloadMetadata(): Promise<void> {
    if (this._dirty) {
      await withTreeLock(() => this._loadFromDisk())
    }
  }

  private async _loadFromDisk(): Promise<void> {
    try {
      if (existsSync(this.metadataPath)) {
        const content = await readFile(this.metadataPath, 'utf-8')
        this.metadata = JSON.parse(content)
        // After loading, reconcile with disk: remove phantom nodes that exist in index
        // but not on disk (createFile writes metadata without disk content, or external
        // file deletions leave stale metadata). Runs once on load, logs before deletion.
        await this.reconcileWithDisk()
      } else {
        await this.saveMetadata()
      }
    } catch (error) {
      console.error('Error loading metadata:', error)
      this.metadata = { folders: [], files: [] }
    }
    this._dirty = false
  }

  /**
   * Disk consistency reconciliation: remove folder/file entries that exist in .tree-fs.json but not on disk.
   * Fixes "phantom node" problem (fs_get_tree returning mcp_test_folder / fs-test-file.md with no disk counterpart).
   * Returns total number of removed entries.
   */
  private async reconcileWithDisk(): Promise<number> {
    if (!this.metadata?.folders || !this.metadata?.files) return 0
    const beforeFolders = this.metadata.folders.length
    const beforeFiles = this.metadata.files.length

    this.metadata.folders = this.metadata.folders.filter(node => {
      if (!existsSync(join(this.basePath, node.path))) {
        console.warn(`[tree-fs] reconcile: remove phantom folder '${node.path}' (not on disk)`)
        return false
      }
      return true
    })
    this.metadata.files = this.metadata.files.filter(node => {
      if (!existsSync(join(this.basePath, node.path))) {
        console.warn(`[tree-fs] reconcile: remove phantom file '${node.path}' (not on disk)`)
        return false
      }
      return true
    })

    const removedFolders = beforeFolders - this.metadata.folders.length
    const removedFiles = beforeFiles - this.metadata.files.length
    if (removedFolders > 0 || removedFiles > 0) {
      await this.saveMetadata()
      console.warn(`[tree-fs] reconcile: removed ${removedFolders} folder(s), ${removedFiles} file(s)`)
    }
    return removedFolders + removedFiles
  }

  private async saveMetadata(): Promise<void> {
    await writeJsonAtomic(this.metadataPath, this.metadata)
  }

  private async verifyTreeFilePersisted(file: FileResponse): Promise<void> {
    const content = await readFile(this.metadataPath, 'utf-8')
    const persisted = JSON.parse(content) as FileSystemMetadata
    const stored = persisted.files?.find(candidate => candidate.id === file.id)
    if (!stored || !samePersistedValue(stored, file)) {
      throw new Error(`Tree metadata did not match the requested update: ${file.path}`)
    }
  }

  async createFolder(request: CreateFolderRequest): Promise<FolderResponse> {
    return withTreeLock(async () => {
    const id = uuidv4()
    const now = new Date()

    let folderPath: string
    let relativePath: string

    if (request.parentId) {
      const parentFolder = this.metadata.folders.find(f => f.id === request.parentId)
      if (!parentFolder) {
        throw new Error(`Parent folder not found: ${request.parentId}`)
      }
      relativePath = join(parentFolder.path, request.name)
    } else {
      relativePath = request.name
    }

    folderPath = join(this.basePath, relativePath)

    // Duplicate-name guard (P0-2): the tree metadata and downstream KB resolvers
    // match by path and take the FIRST hit. Allowing two nodes with the same path
    // makes documents created in the new KB get indexed into the OLD KB's vector
    // collection (verified 2026-09-09). Reject duplicates instead.
    if (this.metadata.folders.some(f => f.path === relativePath)) {
      throw new Error(`Duplicate node path already exists: ${relativePath}`)
    }

    await ensureDirectory(folderPath)

    // Compute kb_id: KB folder uses its own id; sub-folder inherits nearest ancestor KB id
    let kb_id: string | null = null
    if (request.isKnowledgeBase) {
      kb_id = id
    } else if (request.parentId) {
      const parentFolder = this.metadata.folders.find(f => f.id === request.parentId)
      if (parentFolder) {
        kb_id = parentFolder.kb_id || null
      }
    }

    const folder: FolderResponse = {
      id,
      name: request.name,
      description: request.description || '',
      parentId: request.parentId || null,
      path: relativePath,
      type: 'folder',
      childCount: 0,
      documentCount: 0,
      isKnowledgeBase: request.isKnowledgeBase || false,
      kb_id: kb_id as any,
      createdAt: now.toISOString(),
      updatedAt: now.toISOString()
    }

    this.metadata.folders.push(folder)

    if (folder.parentId) {
      const parentFolder = this.metadata.folders.find(f => f.id === folder.parentId)
      if (parentFolder) {
        parentFolder.childCount++
        parentFolder.updatedAt = now.toISOString()
      }
    }

    // Write KB YAML during folder creation
    // Sub-KBs also write an entry into the parent KB's YAML index
    if (request.isKnowledgeBase) {
      try {
        await this.yamlService.create(
          relativePath,
          request.name,
          request.description,
          { id: folder.id }
        )

        // If this KB has a parent KB, add it as a sub-KB document entry in the parent YAML
        if (request.parentId) {
          const parentFolder = this.metadata.folders.find(f => f.id === request.parentId)
          if (parentFolder) {
            const parentKnowledgeBaseId = this.getKnowledgeBaseId(parentFolder.path)
            if (parentKnowledgeBaseId) {
              await this.yamlService.addDocument(parentKnowledgeBaseId, {
                name: request.name,
                description: request.description || `${request.name} sub-knowledge-base`,
                path: relativePath,
                fileType: 'knowledge-base',
                metadata: {
                  type: 'sub-knowledge-base',
                  isKnowledgeBase: true,
                  parentPath: parentFolder.path
                }
              })
            }
          }
        }
      } catch (error) {
        console.error('Failed to create knowledge base YAML:', error)
      }
    }

    await this.saveMetadata()
      this._dirty = false

      return folder
    })
  }

  async createFile(request: CreateFileRequest): Promise<FileResponse> {
    return withTreeLock(async () => {
    const id = uuidv4()
    const now = new Date()

    let filePath: string
    let relativePath: string

    if (request.parentId) {
      const parentFolder = this.metadata.folders.find(f => f.id === request.parentId)
      if (!parentFolder) {
        throw new Error(`Parent folder not found: ${request.parentId}`)
      }
      relativePath = join(parentFolder.path, request.name)
    } else {
      relativePath = request.name
    }

    filePath = join(this.basePath, relativePath)
    const dirPath = dirname(filePath)
    await ensureDirectory(dirPath)

    // Create an empty file on disk so that reconcileWithDisk() doesn't
    // remove it as a "phantom node" on the next metadata reload.
    // fs_create_file is metadata-only (no content), but the file must
    // physically exist for the tree index to remain consistent.
    if (!existsSync(filePath)) {
      await writeFile(filePath, '', 'utf-8')
    }

    const file: FileNode = {
      id,
      name: request.name,
      parentId: request.parentId || null,
      path: relativePath,
      type: 'file',
      fileType: request.fileType || 'unknown',
      fileSize: request.fileSize || 0,
      mimeType: request.mimeType,
      status: 'pending',
      metadata: request.metadata || {},
      description: request.description || '',
      createdAt: now.toISOString(),
      updatedAt: now.toISOString()
    }

    this.metadata.files.push(file)

    if (file.parentId) {
      const parentFolder = await this.getFolderById(file.parentId)
      if (parentFolder) {
        parentFolder.documentCount++
        parentFolder.updatedAt = now.toISOString()
      }
    }

    // Sync with KB YAML index
    await this.updateYamlForFile(file)

    await this.saveMetadata()
      this._dirty = false

      return file
    })
  }

  /**
   * Generate a unique filename within a parent folder. If a file with the same
   * name already exists (in metadata or on disk), append a numeric suffix:
   * "doc.md" -> "doc (1).md" -> "doc (2).md" -> ...
   *
   * This prevents accidental overwrites when re-uploading or re-parsing a
   * document that lands in the same folder.
   */
  getUniqueFileName(parentId: string | null, fileName: string): string {
    const ext = extname(fileName)
    const baseName = basename(fileName, ext)

    const isDuplicate = (candidateName: string): boolean => {
      let candidatePath: string
     if (parentId) {
        const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()
        const parentFolder = this.metadata.folders.find(f => f.id === parentId || norm(f.path) === norm(parentId))
       if (!parentFolder) return false
       candidatePath = join(parentFolder.path, candidateName)
      } else {
        candidatePath = candidateName
      }

      const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()
      const existsInMetadata = this.metadata.files.some(
        f => norm(f.path) === norm(candidatePath)
      )
      if (existsInMetadata) return true

      return existsSync(join(this.basePath, candidatePath))
    }

    if (!isDuplicate(fileName)) return fileName

    let counter = 1
    let candidate = `${baseName} (${counter})${ext}`
    while (isDuplicate(candidate)) {
      counter++
      candidate = `${baseName} (${counter})${ext}`
    }
    return candidate
  }

  async uploadFile(
    parentId: string | null,
    fileBuffer: Buffer,
    originalFilename: string,
    description: string = ''
  ): Promise<FileResponse> {
    // Validate before deduplication, reads, or any filesystem mutations.
    assertSafeFilename(originalFilename)
    return withTreeLock(async () => {
    const id = uuidv4()
    const now = new Date()
    // Auto-dedup: never overwrite an existing file; append " (n)" suffix instead.
    const dedupedFilename = this.getUniqueFileName(parentId, originalFilename)
    const ext = extname(dedupedFilename).toLowerCase()
    const baseName = basename(dedupedFilename, ext)

    // Content dedup: compute hash of incoming buffer before writing.
    const bufferHash = createHash('sha256').update(fileBuffer).digest('hex')

    // Check sibling files for identical content (same parent, same name or size fast path).
    const siblingFiles = this.metadata.files.filter(f => f.parentId === parentId)
    for (const sibling of siblingFiles) {
      // Fast path: same name or same size
      if (sibling.name !== dedupedFilename && sibling.fileSize !== fileBuffer.length) continue
      try {
        const siblingPath = join(this.basePath, sibling.path)
        if (!existsSync(siblingPath)) continue
        const siblingContent = await readFile(siblingPath)
        if (siblingContent.length !== fileBuffer.length) continue
        const siblingHash = createHash('sha256').update(siblingContent).digest('hex')
        if (siblingHash === bufferHash) {
          console.log(`[uploadFile] content dedup: '${originalFilename}' identical to existing '${sibling.name}'`)
          return { ...sibling, deduped: true } as FileResponse
        }
      } catch { /* skip unreadable sibling */ }
    }

    let relativePath: string

   if (parentId) {
      const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()
      const parentFolder = this.metadata.folders.find(f => f.id === parentId || norm(f.path) === norm(parentId))
     if (!parentFolder) {
       throw new Error(`Parent folder not found: ${parentId}`)
     }
      relativePath = join(parentFolder.path, dedupedFilename)
    } else {
      relativePath = dedupedFilename
    }

    const filePath = join(this.basePath, relativePath)
    const dirPath = dirname(filePath)
    await ensureDirectory(dirPath)

    await writeFile(filePath, fileBuffer)

    const stats = await stat(filePath)

    const fileType = ext.replace('.', '') || 'unknown'
    const mimeType = this.getMimeType(ext)

    const file: FileResponse = {
      id,
      name: dedupedFilename,
      parentId: parentId || null,
      path: relativePath,
      fileType,
      fileSize: stats.size,
      mimeType,
      type: 'file',
      status: 'completed',
      metadata: {},
      description: description || '',
      createdAt: now.toISOString(),
      updatedAt: now.toISOString()
    }

    this.metadata.files.push(file)

    if (parentId) {
      const parentFolder = await this.getFolderById(parentId)
      if (parentFolder) {
        parentFolder.documentCount++
        parentFolder.updatedAt = now.toISOString()
      }
    }

    await this.saveMetadata()

    // Sync with KB YAML index
    await this.updateYamlForFile(file)

    this._dirty = false
      return file
    })
  }

  private getMimeType(ext: string): string {
    const mimeTypes: Record<string, string> = {
      '.txt': 'text/plain',
      '.md': 'text/markdown',
      '.markdown': 'text/markdown',
      '.json': 'application/json',
      '.xml': 'application/xml',
      '.csv': 'text/csv',
      '.pdf': 'application/pdf',
      '.doc': 'application/msword',
      '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
      '.xls': 'application/vnd.ms-excel',
      '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
      '.ppt': 'application/vnd.ms-powerpoint',
      '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
      // Image
      '.png': 'image/png',
      '.jpg': 'image/jpeg',
      '.jpeg': 'image/jpeg',
      '.gif': 'image/gif',
      '.bmp': 'image/bmp',
      '.webp': 'image/webp',
      '.svg': 'image/svg+xml',
      '.ico': 'image/x-icon',
      // Video
      '.mp4': 'video/mp4',
      '.webm': 'video/webm',
      '.ogv': 'video/ogg',
      '.mov': 'video/quicktime',
      '.mkv': 'video/x-matroska',
      '.avi': 'video/x-msvideo',
      '.flv': 'video/x-flv',
      '.wmv': 'video/x-ms-wmv',
      // Audio
      '.mp3': 'audio/mpeg',
      '.wav': 'audio/wav',
      '.ogg': 'audio/ogg',
      '.aac': 'audio/aac',
      '.flac': 'audio/flac',
      '.m4a': 'audio/mp4',
      '.wma': 'audio/x-ms-wma',
      '.opus': 'audio/opus',
      '.html': 'text/html',
      '.htm': 'text/html',
      '.css': 'text/css',
      '.js': 'application/javascript',
      '.ts': 'application/typescript',
      '.py': 'text/x-python',
      '.java': 'text/x-java',
      '.c': 'text/x-c',
      '.cpp': 'text/x-c++',
      '.h': 'text/x-c-header',
      '.go': 'text/x-go',
      '.rs': 'text/x-rust',
      '.rb': 'text/x-ruby',
      '.php': 'text/x-php',
      '.sql': 'text/x-sql',
      '.sh': 'application/x-sh',
      '.bat': 'application/x-bat',
      '.ps1': 'application/x-powershell',
      '.yaml': 'text/yaml',
      '.yml': 'text/yaml',
      '.zip': 'application/zip',
      '.rar': 'application/x-rar-compressed',
      '.7z': 'application/x-7z-compressed',
      '.tar': 'application/x-tar',
      '.gz': 'application/gzip'
    }
    return mimeTypes[ext.toLowerCase()] || 'application/octet-stream'
  }

  /**
   * Traverse upward from a folder to find the nearest knowledge base ID
   * Supports sub-KBs: returns the folder if it is a KB, otherwise traverses parentId chain
   */
  getKnowledgeBaseIdByFolder(folder: FolderResponse | null): string | null {
    if (!folder) return null
    let cur: FolderResponse | undefined = folder
    while (cur) {
      if (cur.isKnowledgeBase) return cur.path
      cur = cur.parentId
        ? this.metadata.folders.find(f => f.id === cur!.parentId)
        : undefined
    }
    return null
  }

  /**
   * Traverse upward from a file path to find the nearest knowledge base ID
   * Shorten path segments and match folders with isKnowledgeBase=true
   */
  private getKnowledgeBaseId(filePath: string): string | null {
    const parts = filePath.split(/[/\\]/)

    // Walk from longest path to shortest to find the nearest KB ancestor
    for (let i = parts.length; i > 0; i--) {
      // Rebuild candidate path by joining the first i segments
      const candidatePath = parts.slice(0, i).join('/')
      const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()
      const folder = this.metadata.folders.find(
        f => f.isKnowledgeBase && norm(f.path) === norm(candidatePath)
      )
      if (folder) return folder.path
    }

    return null
  }

  /**
   * Like getKnowledgeBaseId but returns the KB's UUID (folder.id) for backend
   * graph/vector calls, not the path. Backend keys graph nodes by UUID so we
   * must send the UUID to avoid ghost duplicates. Falls back to folder.path
   * only when id is missing.
   */
  private getKnowledgeBaseUuid(filePath: string): string | null {
    const parts = filePath.split(/[/\\]/)
    for (let i = parts.length; i > 0; i--) {
      const candidatePath = parts.slice(0, i).join('/')
      const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()
      const folder = this.metadata.folders.find(
        f => f.isKnowledgeBase && norm(f.path) === norm(candidatePath)
      )
      if (folder) return folder.id || folder.path
    }
    return null
  }

  /**
   * Synchronize the KB YAML index update.
   * First match by path, then traverse parentId chain upward for sub-KBs.
   *
   * Existing callers retain the historical best-effort behavior. The strict
   * updateFile path opts into a typed failure and a read-back verification so
   * a resolved promise never implies that YAML was persisted when it was not.
   */
  private async updateYamlForFile(file: FileNode, preservedTags?: string[], preservedIndex?: { vector_index?: Record<string, any>; graph_index?: Record<string, any> }, strict = false): Promise<boolean> {
    try {
      // First match by path
      let knowledgeBaseId = this.getKnowledgeBaseId(file.path)
      // Then traverse parentId chain (supports sub-KBs)
      if (!knowledgeBaseId && file.parentId) {
        let cur = this.metadata.folders.find(f => f.id === file.parentId)
        while (cur) {
          if (cur.isKnowledgeBase) { knowledgeBaseId = cur.path; break }
          cur = cur.parentId
            ? this.metadata.folders.find(f => f.id === cur!.parentId)
            : undefined
        }
      }
      if (!knowledgeBaseId) return true

      await this.yamlService.addDocument(knowledgeBaseId, {
        id: file.id,
        name: file.name,
        description: file.description,
        path: file.path,
        fileType: file.fileType,
        fileSize: file.fileSize,
        metadata: file.metadata,
        tags: preservedTags,
        // delete-then-add 重建条目时保留索引状态（vector_index/graph_index 由 backend 写回，
        // 丢了会让文档看似未索引，直到下次索引写回才恢复）
        vector_index: preservedIndex?.vector_index,
        graph_index: preservedIndex?.graph_index,
      })

      if (strict) {
        await this.verifyYamlFilePersisted(knowledgeBaseId, file, preservedTags, preservedIndex)
      }
      return true
    } catch (error) {
      console.error('Failed to update knowledge base YAML:', error)
      if (strict) {
        if (error instanceof MetadataPersistenceError) throw error
        throw new MetadataPersistenceError(
          `Failed to persist knowledge base YAML for ${file.path}`,
          'yaml',
          error,
        )
      }
      return false
    }
  }

  /** Verify the document entry by reading the YAML back from disk. */
  private async verifyYamlFilePersisted(
    knowledgeBaseId: string,
    file: FileNode,
    preservedTags?: string[],
    preservedIndex?: { vector_index?: Record<string, any>; graph_index?: Record<string, any> },
  ): Promise<void> {
    const data = await this.yamlService.read(knowledgeBaseId)
    const norm = (p: string) => (p || '').replace(/\\/g, '/')
    const document = data?.documents?.find(doc => norm(doc.path || '') === norm(file.path))
    if (!document) {
      throw new Error(`YAML document entry was not found after write: ${file.path}`)
    }

    const matches = (
      document.id === file.id
      && document.name === file.name
      && document.description === file.description
      && norm(document.path || '') === norm(file.path)
      && document.file_type === file.fileType
      && samePersistedValue(document.file_size, file.fileSize)
      && samePersistedValue(document.metadata, file.metadata)
      && (preservedTags === undefined || samePersistedValue(document.tags, preservedTags))
      && (preservedIndex?.vector_index === undefined || samePersistedValue(document.vector_index, preservedIndex.vector_index))
      && (preservedIndex?.graph_index === undefined || samePersistedValue(document.graph_index, preservedIndex.graph_index))
    )
    if (!matches) {
      throw new Error(`YAML document entry did not match the requested update: ${file.path}`)
    }
  }

  /**
   * Read tags recorded in KB YAML for a file (call before removeFileFromYaml to preserve tags during update).
   */
  private async readYamlDocTags(filePath: string): Promise<string[] | undefined> {
    try {
      const knowledgeBaseId = this.getKnowledgeBaseId(filePath)
      if (!knowledgeBaseId) return undefined
      const data = await this.yamlService.read(knowledgeBaseId)
      if (!data?.documents) return undefined
      const norm = (p: string) => p.replace(/\\/g, '/')
      const existing = data.documents.find(d => norm(d.path || '') === norm(filePath))
      return existing?.tags
    } catch {
      return undefined
    }
  }

  /**
   * Read vector_index/graph_index recorded in KB YAML for a file.
   * Mirrors readYamlDocTags — used by delete-then-add rebuilds so index state survives.
   */
  private async readYamlDocIndexes(filePath: string): Promise<{ vector_index?: Record<string, any>; graph_index?: Record<string, any> } | undefined> {
    try {
      const knowledgeBaseId = this.getKnowledgeBaseId(filePath)
      if (!knowledgeBaseId) return undefined
      const data = await this.yamlService.read(knowledgeBaseId)
      if (!data?.documents) return undefined
      const norm = (p: string) => p.replace(/\\/g, '/')
      const existing = data.documents.find(d => norm(d.path || '') === norm(filePath))
      if (!existing) return undefined
      return {
        vector_index: existing.vector_index,
        graph_index: existing.graph_index,
      }
    } catch {
      return undefined
    }
  }

  private async removeFileFromYaml(file: FileResponse, strict = false): Promise<void> {
    try {
      let knowledgeBaseId = this.getKnowledgeBaseId(file.path)
      // Fallback: walk the parentId chain up to the nearest KB ancestor.
      if (!knowledgeBaseId && file.parentId) {
        let cur = this.metadata.folders.find(f => f.id === file.parentId)
        while (cur) {
          if (cur.isKnowledgeBase) { knowledgeBaseId = cur.path; break }
          cur = cur.parentId
            ? this.metadata.folders.find(f => f.id === cur!.parentId)
            : undefined
        }
      }
      if (!knowledgeBaseId) return

      await this.yamlService.removeDocument(knowledgeBaseId, file.path)
    } catch (error) {
      console.error('Failed to remove file from knowledge base YAML:', error)
      if (strict) {
        throw new MetadataPersistenceError(
          `Failed to persist knowledge base YAML while removing ${file.path}`,
          'yaml',
          error,
        )
      }
    }
  }

  async getFolderById(id: string): Promise<FolderResponse | null> {
    const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()
    return this.metadata.folders.find(f => f.id === id || norm(f.path) === norm(id)) || null
  }

  async getFileById(id: string): Promise<FileResponse | null> {
    return this.metadata.files.find(f => f.id === id) || null
  }

  async getNodeById(id: string): Promise<TreeNodeResponse | null> {
    const folder = this.metadata.folders.find(f => f.id === id)
    if (folder) {
      return this.serializeFolder(folder, 0)
    }

    const file = this.metadata.files.find(f => f.id === id)
    if (file) {
      return this.serializeFile(file)
    }

    return null
  }

  async getChildren(parentId: string | null = null): Promise<TreeNodeResponse[]> {
    const result: TreeNodeResponse[] = []

    const childFolders = this.metadata.folders.filter(f => f.parentId === parentId)
    for (const folder of childFolders) {
      result.push(this.serializeFolder(folder, 0))
    }

    const childFiles = this.metadata.files.filter(f => f.parentId === parentId)
    for (const file of childFiles) {
      result.push(this.serializeFile(file))
    }

    return result
  }

  async getAllNodes(): Promise<TreeNodeResponse[]> {
    const rootFolders = this.metadata.folders.filter(f => f.parentId === null)
    const result: TreeNodeResponse[] = []

    for (const folder of rootFolders) {
      result.push(await this.buildTreeNode(folder, 0))
    }

    const rootFiles = this.metadata.files.filter(f => f.parentId === null)
    for (const file of rootFiles) {
      result.push(this.serializeFile(file))
    }

    return result
  }

  async getTree(): Promise<TreeNodeResponse[]> {
    return this.getAllNodes()
  }

  private async buildTreeNode(folder: FolderResponse, depth: number): Promise<TreeNodeResponse> {
    const node = this.serializeFolder(folder, depth)

    const childFolders = this.metadata.folders.filter(f => f.parentId === folder.id)
    for (const childFolder of childFolders) {
      node.children = node.children || []
      node.children.push(await this.buildTreeNode(childFolder, depth + 1))
    }

    const childFiles = this.metadata.files.filter(f => f.parentId === folder.id)
    for (const childFile of childFiles) {
      node.children = node.children || []
      node.children.push(this.serializeFile(childFile))
    }

    return node
  }

  async updateFolder(id: string, request: UpdateFolderRequest): Promise<FolderResponse> {
    const folderIndex = this.metadata.folders.findIndex(f => f.id === id)
    if (folderIndex === -1) {
      throw new Error(`Folder not found: ${id}`)
    }

    const folder = this.metadata.folders[folderIndex]
    const now = new Date().toISOString()

    // When name changes, sync path: rename dir on disk + update descendant paths
    let newPath = folder.path
    if (request.name && request.name !== folder.name) {
      const dir = dirname(folder.path)
      newPath = dir !== '.' ? join(dir, request.name) : request.name
      const oldAbs = join(this.basePath, folder.path)
      const newAbs = join(this.basePath, newPath)
      if (existsSync(oldAbs)) {
        await rename(oldAbs, newAbs)
      }
      // Update descendant folders' paths
      for (const df of this.metadata.folders) {
        if (df.id !== folder.id && df.path === folder.path) continue
        if (df.path.startsWith(folder.path + '\\') || df.path.startsWith(folder.path + '/')) {
          df.path = newPath + df.path.slice(folder.path.length)
        }
      }
      // Update descendant files' paths
      for (const df of this.metadata.files) {
        if (df.path.startsWith(folder.path + '\\') || df.path.startsWith(folder.path + '/')) {
          df.path = newPath + df.path.slice(folder.path.length)
        }
      }
      // Update YAML for knowledge-base folders (the .yml moved with dir rename)
      try {
        const yamlData = await this.yamlService.read(newPath)
        if (yamlData) {
          yamlData.knowledge_base.path = newPath
          yamlData.knowledge_base.root_path = join(this.basePath, newPath)
          if (request.name) yamlData.knowledge_base.name = request.name
          yamlData.knowledge_base.updated_at = now
          // Rebuild YAML at new path with correct path info
          const docs = [...(yamlData.documents || [])]
          await this.yamlService.create(
            newPath,
            yamlData.knowledge_base.name,
            request.description ?? yamlData.knowledge_base.description,
            { id: yamlData.knowledge_base.id || folder.id }
          )
          if (docs.length > 0) {
            // Rebase document paths from old KB path to new KB path
            const norm = (p: string) => (p || '').replace(/\\/g, '/')
            const oldPrefix = norm(folder.path) + '/'
            const newPrefix = norm(newPath) + '/'
            for (const d of docs) {
              const np = norm(d.path)
              if (np.startsWith(oldPrefix)) {
                d.path = newPrefix + np.slice(oldPrefix.length)
              } else {
                // Fallback: rebuild path from basename
                const base = np.split('/').pop() || d.path || d.name
                d.path = newPrefix + base
              }
            }
            await this.yamlService.addDocuments(newPath, docs.map(d => ({
              name: d.name,
              description: d.description,
              path: d.path,
              fileType: d.file_type,
              fileSize: d.file_size,
              metadata: d.metadata || {},
              tags: d.tags,
            })))
          }
        }
      } catch {
        // YAML may not exist yet; ok
      }
    }

    // CONTAINER-1 (2026-12-15): a sub-KB rename must also update its container
    // entry in the parent KB's YAML. createFolder wrote that entry with the
    // original name/path; a rename only rewrote the moved sub-KB's own YAML,
    // so the parent YAML kept the stale name/path (kb_get_documents reads the
    // parent YAML and displayed the old container).
    if (newPath !== folder.path && folder.isKnowledgeBase && folder.parentId) {
      try {
        const normP = (p: string) => (p || '').replace(/\\/g, '/')
        const parentFolder = this.metadata.folders.find(f => f.id === folder.parentId)
        if (parentFolder) {
          const data = await this.yamlService.read(parentFolder.path)
          const oldNorm = normP(folder.path)
          const entry = (data?.documents || []).find(
            (d: any) => d.file_type === 'knowledge-base' && normP(d.path) === oldNorm
          )
          if (entry) {
            await this.yamlService.removeDocument(parentFolder.path, entry.path)
            await this.yamlService.addDocument(parentFolder.path, {
              name: request.name || folder.name,
              description: entry.description || '',
              path: newPath,
              fileType: 'knowledge-base',
              metadata: entry.metadata,
            })
          }
        }
      } catch (e) {
        console.error('[updateFolder] parent container entry sync failed:', e)
        // YAML may not exist yet; non-fatal
      }
    }

    const updatedFolder: FolderResponse = {
      ...folder,
      ...request,
      path: newPath,
      updatedAt: now
    }

    // BUGFIX: description 更新同步到 yml 头 + 父库 KB 容器条目
    // (kb_get_documents 读父库 yml documents; 子KB容器条目存于父库 yml,
    //  不同步则容器条目显示旧描述)
    if (request.description && folder.isKnowledgeBase) {
      try {
        const normP = (p: string) => (p || '').replace(/\\/g, '/')
        // 1) 子库自身 yml 头描述
        await this.yamlService.updateInfo(newPath, { description: request.description })
        // 2) 父库 yml documents 中的容器条目描述
        const parentFolder = folder.parentId
          ? this.metadata.folders.find((f) => f.id === folder.parentId)
          : undefined
        if (parentFolder) {
          const data = await this.yamlService.read(parentFolder.path)
          const entry = (data?.documents || []).find(
            (d) => d.file_type === 'knowledge-base' && normP(d.path) === normP(newPath)
          )
          if (entry) {
            await this.yamlService.addDocument(parentFolder.path, {
              name: entry.name,
              description: request.description,
              path: entry.path,
              fileType: 'knowledge-base',
            })
          }
        }
      } catch (e) {
        console.error('[updateFolder] yml description sync failed:', e)
        // YAML may not exist yet; non-fatal
      }
    }

    this.metadata.folders[folderIndex] = updatedFolder
    await this.saveMetadata()

    return updatedFolder
  }


  /**
   * Update file metadata and sync with KB YAML index.
   */
  async updateFile(id: string, request: UpdateFileRequest): Promise<PersistedFileResponse> {
    const fileIndex = this.metadata.files.findIndex(f => f.id === id)
    if (fileIndex === -1) {
      throw new Error(`File not found: ${id}`)
    }

    const file = this.metadata.files[fileIndex]
    const now = new Date().toISOString()

    // Clean undefined entries so name is not accidentally wiped.
    const cleanRequest: any = {}
    for (const key of Object.keys(request)) {
      if ((request as any)[key] !== undefined) {
        cleanRequest[key] = (request as any)[key]
      }
    }

    // If name changed, rename the file on disk and update path so they stay in sync.
    let newPath = file.path
    if (cleanRequest.name && cleanRequest.name !== file.name) {
      const dir = dirname(file.path)
      newPath = dir ? join(dir, cleanRequest.name) : cleanRequest.name
      const oldAbs = join(this.basePath, file.path)
      const newAbs = join(this.basePath, newPath)
      if (existsSync(oldAbs)) {
        await rename(oldAbs, newAbs)
      }
      const stats = await stat(newAbs).catch(() => null)
      if (stats) cleanRequest.fileSize = stats.size
    }

    const updatedFile: FileResponse = {
      ...file,
      ...cleanRequest,
      path: newPath,
      updatedAt: now
    }

    // Capture existing tags + index state first -- removeFileFromYaml deletes the entire entry, and subsequent addDocument without existingIndex would lose them
    const preservedTags = await this.readYamlDocTags(file.path)
    const preservedIndex = await this.readYamlDocIndexes(file.path)
    // Remove old entry from KB YAML, then add the updated one (path may have changed).
    // strict=true makes YAML failure observable to callers and verifies the entry by
    // reading it back before this method can report success.
    await this.removeFileFromYaml(file, true)
    await this.updateYamlForFile(updatedFile, preservedTags, preservedIndex, true)

    this.metadata.files[fileIndex] = updatedFile
    try {
      await this.saveMetadata()
      await this.verifyTreeFilePersisted(updatedFile)
    } catch (error) {
      this._dirty = true
      console.error('Failed to persist tree metadata:', error)
      throw new MetadataPersistenceError(
        `Failed to persist tree metadata for ${updatedFile.path}`,
        'tree',
        error,
      )
    }

    // Rename (path change) must sync indexes the same way a move does:
    // delete old-path vector chunks + graph node, index the new path.
    // Without this, renamed docs left stale chunks under the old path and
    // search kept returning old-name/old-content hits (silent staleness).
    if (newPath !== file.path) {
      this.triggerReindexAfterMove(file, updatedFile).catch((e) => {
        console.warn(`[updateFile] rename index sync failed (non-fatal):`, e)
      })
    }

    return {
      ...updatedFile,
      persistence: { tree: true, yaml: true },
    }
  }


  async deleteFolder(id: string): Promise<DeleteResponse> {
    const folder = this.metadata.folders.find(f => f.id === id)
    if (!folder) {
      throw new Error(`Folder not found: ${id}`)
    }

    const childFolders = this.metadata.folders.filter(f => f.parentId === id)
    for (const childFolder of childFolders) {
      await this.deleteFolder(childFolder.id)
    }

    const childFiles = this.metadata.files.filter(f => f.parentId === id)
    for (const childFile of childFiles) {
      await this.deleteFile(childFile.id)
    }

    const folderPath = join(this.basePath, folder.path)
    // 同名 path 安全: 重复创建的同名 KB 共享同一磁盘目录,
    // 删除其中一个时只移除元数据, 不得连带删除其他 KB 的磁盘数据
    const sharedPath = this.metadata.folders.some(f => f.id !== id && f.path === folder.path)
    if (existsSync(folderPath) && !sharedPath) {
      await this.deleteDirectoryRecursive(folderPath)
    }

    this.metadata.folders = this.metadata.folders.filter(f => f.id !== id)

    if (folder.parentId) {
      const parentFolder = this.metadata.folders.find(f => f.id === folder.parentId)
      if (parentFolder) {
        parentFolder.childCount--
        parentFolder.updatedAt = new Date().toISOString()
      }
    }

    await this.saveMetadata()

    // Clean up KB YAML when deleting a knowledge-base folder
    if (folder.isKnowledgeBase) {
      try {
        await this.yamlService.delete(folder.path)
      } catch (error) {
        console.error('Failed to delete knowledge base YAML:', error)
      }

      // Clean up the parent KB's YAML index entry for this sub-KB
      if (folder.parentId) {
        const parentFolder = this.metadata.folders.find(f => f.id === folder.parentId)
        if (parentFolder && parentFolder.isKnowledgeBase) {
          try {
            await this.yamlService.removeDocument(parentFolder.path, folder.path)
          } catch (error) {
            console.error('Failed to remove sub-knowledge-base from parent YAML:', error)
          }
        }
      }

      // Fire-and-forget: clean vector collection + graph data for this KB.
      // Backend auto-cleans both kb_<uuid> and kb_<path> naming conventions.
      const kbId = folder.id || folder.path
      const backendUrl = getDynamicBackendUrl()
      backendFetch(backendUrl, `/api/v1/search/kb/${encodeURIComponent(kbId)}`, {
        method: 'DELETE',
      }).then(() => {
        console.log(`[deleteFolder] cleaned vector collection for KB: ${kbId}`)
      }).catch((e) => {
        console.warn(`[deleteFolder] vector collection cleanup failed (non-fatal):`, e)
      })
      backendFetch(backendUrl, `/api/v1/graph/kb/${encodeURIComponent(kbId)}`, {
        method: 'DELETE',
      }).then(() => {
        console.log(`[deleteFolder] cleaned graph data for KB: ${kbId}`)
      }).catch((e) => {
        console.warn(`[deleteFolder] graph data cleanup failed (non-fatal):`, e)
      })
    }

    return {
      success: true,
      deletedId: id,
      message: `Folder "${folder.name}" deleted successfully`
    }
  }

  async deleteFile(id: string): Promise<DeleteResponse> {
    const file = this.metadata.files.find(f => f.id === id)
    if (!file) {
      throw new Error(`File not found: ${id}`)
    }

    const filePath = join(this.basePath, file.path)
    if (existsSync(filePath)) {
      await unlink(filePath)
    }

    // Delete associated images (flat images/ dir, delete by metadata.imagePaths)
    const kbPath = this.getKnowledgeBaseId(file.path)
    if (kbPath) {
      // Prefer metadata.imagePaths (flat path images/xxx.jpg)
      const imgPaths: string[] = (file.metadata as any)?.imagePaths || []
      if (imgPaths.length > 0) {
        for (const relPath of imgPaths) {
          const absImg = join(this.basePath, kbPath, relPath)
          if (existsSync(absImg)) {
            try { await unlink(absImg) } catch {}
          }
        }
      }
      // Compat: legacy images/{docStem}/ subdirectory (pre-migration data)
      const docStem = file.name.replace(/\.[^.]+$/, '')
      const oldImagesDir = join(this.basePath, kbPath, 'images', docStem)
      if (existsSync(oldImagesDir)) {
        try { await this.deleteDirectoryRecursive(oldImagesDir) } catch {}
      }
    }

    this.metadata.files = this.metadata.files.filter(f => f.id !== id)

    if (file.parentId) {
      const parentFolder = await this.getFolderById(file.parentId)
      if (parentFolder) {
        parentFolder.documentCount--
        parentFolder.updatedAt = new Date().toISOString()
      }
    }

    await this.saveMetadata()

    // Sync delete doc entry from YAML
    await this.removeFileFromYaml(file)

    // Fire-and-forget: clean up vector chunks + graph node for the deleted file.
    // Without this, deleted documents leave orphaned vectors in ChromaDB and
    // stale nodes in Neo4j, causing phantom search results.
    this.cleanupIndexOnDelete(file).catch((e) => {
      console.warn(`[deleteFile] index cleanup failed (non-fatal):`, e)
    })

    return {
      success: true,
      deletedId: id,
      message: `File "${file.name}" deleted successfully`
    }
  }

  /**
   * Clean up vector chunks and graph node when a document is deleted.
   * Fire-and-forget: failures don't block the delete operation.
   */
  private async cleanupIndexOnDelete(file: FileResponse): Promise<void> {
    try {
      const backendUrl = getDynamicBackendUrl()
      const kbId = this.getKnowledgeBaseUuid(file.path)
      const docPath = file.path

      // 1. Delete graph node (cross-KB shared entities are preserved)
      try {
        await backendFetch(backendUrl, `/api/v1/graph/document?doc_path=${encodeURIComponent(docPath)}`, {
          method: 'DELETE',
        })
        console.log(`[deleteFile] cleaned graph node: ${docPath}`)
      } catch (e) { console.warn('[deleteFile] graph cleanup failed (non-fatal):', e) }

      // 2. Delete vector chunks
      if (kbId) {
        try {
          await backendFetch(backendUrl, `/api/v1/search/document?kb_id=${encodeURIComponent(kbId)}&doc_path=${encodeURIComponent(docPath)}`, {
            method: 'DELETE',
          })
          console.log(`[deleteFile] cleaned vector chunks: ${docPath}`)
        } catch (e) { console.warn('[deleteFile] vector cleanup failed (non-fatal):', e) }
      }
    } catch (err) {
      console.error('[deleteFile] index cleanup failed (non-fatal):', err)
    }
  }

  /**
   * Recursively delete a directory tree.
   */
  private async deleteDirectoryRecursive(dirPath: string): Promise<void> {
    if (!existsSync(dirPath)) return

    try {
      const entries = await readdir(dirPath, { withFileTypes: true })

      for (const entry of entries) {
        const fullPath = join(dirPath, entry.name)
        if (entry.isDirectory()) {
          await this.deleteDirectoryRecursive(fullPath)
        } else {
          await unlink(fullPath)
        }
      }

      await rmdir(dirPath)
    } catch (error) {
      console.error(`Error deleting directory ${dirPath}:`, error)
    }
  }

  private serializeFolder(folder: FolderResponse, depth: number): TreeNodeResponse {
    return {
      id: folder.id,
      name: folder.name,
      type: 'folder',
      parentId: folder.parentId,
      path: folder.path,
      description: folder.description,
      childCount: folder.childCount,
      documentCount: folder.documentCount,
      isKnowledgeBase: folder.isKnowledgeBase,
      createdAt: folder.createdAt,
      updatedAt: folder.updatedAt,
      depth,
      expanded: false,
      selected: false,
      loading: false,
      children: []
    }
  }

  private serializeFile(file: FileResponse): TreeNodeResponse {
    return {
      id: file.id,
      name: file.name,
      type: 'file',
      parentId: file.parentId,
      path: file.path,
      description: file.description,
      fileType: file.fileType,
      fileSize: file.fileSize,
      mimeType: file.mimeType,
      createdAt: file.createdAt,
      updatedAt: file.updatedAt,
      depth: 0,
      expanded: false,
      selected: false
    }
  }

  async getFolderCount(): Promise<number> {
    return this.metadata.folders.length
  }

  getFolderCountSync(): number {
    return this.metadata.folders.length
  }

  async getFileCount(): Promise<number> {
    return this.metadata.files.length
  }

  getFileCountSync(): number {
    return this.metadata.files.length
  }

  async getTotalCount(): Promise<number> {
    return this.metadata.folders.length + this.metadata.files.length
  }

  // ---- Knowledge-base management helpers -----------------------------------

  /**
   * Look up a file node by its storage-relative path.
   */
  async getFileByPath(path: string): Promise<FileResponse | null> {
    const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()
    return this.metadata.files.find(f => norm(f.path) === norm(path)) || null
  }

  /**
   * getFileByPath with one forced disk reload on a miss.
   *
   * The in-memory index is authoritative only within THIS worker process
   * (module-level singleton + _dirty never re-armed). In multi-worker dev
   * deployments another worker may have created/renamed the file after our
   * last load, so a miss here would report a false 404 — observed as
   * "Document not found" when kb_doc_move followed kb_doc_update_meta ~0.3s
   * later and landed on a different worker. Genuine misses pay one extra
   * disk read; hits keep the fast path.
   */
  async getFileByPathWithReload(path: string): Promise<FileResponse | null> {
    const hit = await this.getFileByPath(path)
    if (hit) return hit
    await withTreeLock(() => this._loadFromDisk())
    return this.getFileByPath(path)
  }

  /**
   * Resolve a docPath to its full storage-relative path.
   *
   * If *docPath* already contains a path separator it is treated as a
   * full relative path.  If it is a bare filename, the KB folder path
   * looked up by *kbId* is prepended.
   *
   * Returns null when the resolved path does not match any stored file.
   */
    async resolveDocPath(kbId: string, docPath: string): Promise<string | null> {
    const hasSep = docPath.includes('\\') || docPath.includes('/')
    const docNorm = docPath.replace(/\\/g, '/')
    const folder = this.metadata.folders.find(
      (f) => f.isKnowledgeBase && (f.id === kbId || f.path.replace(/\\/g, '/') === kbId)
    )
    const folderNorm = folder ? folder.path.replace(/\\/g, '/') : null
    let resolved: string | null = null
    if (hasSep && folderNorm
        && (docNorm === folderNorm || docNorm.startsWith(folderNorm + '/'))) {
      // Storage-relative path already under this KB's folder — use as-is.
      resolved = docNorm
    } else if (hasSep && !folderNorm) {
      // Storage-relative path (legacy callers pass "KB名/doc.md"); KB unmatchable.
      resolved = docNorm
    } else if (folder) {
      // KB-root-relative (bare filename, "experience/exp.md", subdirs): prepend.
      resolved = folderNorm + '/' + docNorm
    }
    if (!resolved) return null
    const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()
    if (this.metadata.files.find((f) => norm(f.path) === norm(resolved))) return resolved
    // Metadata-miss fallback: files written to disk WITHOUT tree registration
    // (experience docs are created by the backend experience service and never
    // synced into .tree-fs.json) were unreadable through /api/kb/document —
    // the Laya judge's server-side reference fetch rides this endpoint, so
    // every unregistered hit was fail-closed out of retrieval (measured
    // 2026-10-05: 10 experience docs across 9 KBs, whole judge batches
    // dropped). readDocument() resolves by path on disk anyway, so accept a
    // physically-existing, storage-root-contained file the metadata lost.
    return (await this.existsUnregistered(resolved)) ? resolved : null
  }

  /**
   * True when `relPath` (storage-relative, forward slashes) names an existing
   * FILE on disk that stays inside the storage root. Defense: reject any '..'
   * segment outright, then re-verify containment via path.relative in case a
   * case/separator trick slips past the string check.
   */
  private async existsUnregistered(relPath: string): Promise<boolean> {
    if (!relPath || relPath.startsWith('/') || relPath.split('/').includes('..')) return false
    const root = resolve(this.basePath)
    const abs = resolve(join(root, relPath))
    const rel = relative(root, abs)
    if (rel.startsWith('..') || isAbsolute(rel) || !rel) return false
    try {
      return (await stat(abs)).isFile()
    } catch {
      return false
    }
  }
  /**
   * Overwrite a file's on-disk content and refresh its size in metadata.
   */
  async updateFileContent(id: string, content: string | Buffer): Promise<FileResponse> {
    const fileIndex = this.metadata.files.findIndex(f => f.id === id)
    if (fileIndex === -1) {
      throw new Error(`File not found: ${id}`)
    }
    const file = this.metadata.files[fileIndex]
    const filePath = join(this.basePath, file.path)
    const buffer = typeof content === 'string' ? Buffer.from(content, 'utf-8') : content
    await writeFile(filePath, buffer)
    const stats = await stat(filePath)
    const now = new Date().toISOString()
    const updatedFile: FileResponse = {
      ...file,
      fileSize: stats.size,
      updatedAt: now,
    }
    // Capture existing tags + index state first (same as updateFile, avoid tag loss in delete-then-add flow)
    const preservedTags = await this.readYamlDocTags(file.path)
    const preservedIndex = await this.readYamlDocIndexes(file.path)
    // Sync KB YAML index so document listings reflect the new size
    await this.removeFileFromYaml(file)
    await this.updateYamlForFile(updatedFile, preservedTags, preservedIndex)
    this.metadata.files[fileIndex] = updatedFile
    await this.saveMetadata()
    return updatedFile
  }

  /**
   * Update file content by its storage-relative path.
   */
  async updateFileContentByPath(path: string, content: string | Buffer): Promise<FileResponse | null> {
    const file = await this.getFileByPath(path)
    if (!file) return null
    return this.updateFileContent(file.id, content)
  }

  /**
   * Move a file to a different parent folder, auto-dedup on collision.
   */
  async moveFile(id: string, targetParentId: string | null): Promise<FileResponse> {
    const fileIndex = this.metadata.files.findIndex(f => f.id === id)
    if (fileIndex === -1) {
      throw new Error(`File not found: ${id}`)
    }
    const file = this.metadata.files[fileIndex]

    let targetFolderPath: string
    if (targetParentId) {
      const targetFolder = this.metadata.folders.find(f => f.id === targetParentId)
      if (!targetFolder) {
        throw new Error(`Target folder not found: ${targetParentId}`)
      }
      targetFolderPath = targetFolder.path
    } else {
      targetFolderPath = ''
    }

    const newName = this.getUniqueFileName(targetParentId, file.name)
    const newRelativePath = targetFolderPath ? join(targetFolderPath, newName) : newName
    const oldAbs = join(this.basePath, file.path)
    const newAbs = join(this.basePath, newRelativePath)

    await ensureDirectory(dirname(newAbs))

    if (existsSync(oldAbs)) {
      await rename(oldAbs, newAbs)
    }

    // Move associated images (flat images/ dir, migrate by metadata.imagePaths)
    const docStem = file.name.replace(/\.[^.]+$/, '')
    const oldKbPath = this.getKnowledgeBaseId(file.path)
    const imgPaths: string[] = (file.metadata as any)?.imagePaths || []
    if (imgPaths.length > 0 && oldKbPath) {
      const newImagesDir = join(this.basePath, targetFolderPath, 'images')
      await ensureDirectory(newImagesDir)
      for (const relPath of imgPaths) {
        const oldImg = join(this.basePath, oldKbPath, relPath)
        const imgName = basename(relPath)
        const newImg = join(newImagesDir, imgName)
        if (existsSync(oldImg)) {
          try { await cp(oldImg, newImg); await unlink(oldImg).catch(() => {}) } catch {}
        }
      }
    }
    // Compat: legacy images/{docStem}/ subdirectory
    const oldImagesDir = oldKbPath ? join(this.basePath, oldKbPath, 'images', docStem) : ''
    if (existsSync(oldImagesDir)) {
      const newOldDir = join(this.basePath, targetFolderPath, 'images', docStem)
      await ensureDirectory(newOldDir)
      try {
        await cp(oldImagesDir, newOldDir, { recursive: true })
        await rm(oldImagesDir, { recursive: true, force: true }).catch(() => {})
      } catch {}
    }

    // Update imagePaths in metadata (flat path, no docStem prefix change needed)
    let updatedMetadata = file.metadata || {}

    if (file.parentId) {
      const oldParent = await this.getFolderById(file.parentId)
      if (oldParent) {
        oldParent.documentCount--
        oldParent.updatedAt = new Date().toISOString()
      }
    }

    const now = new Date().toISOString()
    const movedFile: FileResponse = {
      ...file,
      name: newName,
      parentId: targetParentId || null,
      path: newRelativePath,
      metadata: updatedMetadata,
      updatedAt: now,
    }
    this.metadata.files[fileIndex] = movedFile

    if (targetParentId) {
      const newParent = await this.getFolderById(targetParentId)
      if (newParent) {
        newParent.documentCount++
        newParent.updatedAt = now
      }
    }

    const preservedTags = await this.readYamlDocTags(file.path)
    const preservedIndex = await this.readYamlDocIndexes(file.path)
    await this.removeFileFromYaml(file)
    await this.updateYamlForFile(movedFile, preservedTags, preservedIndex)
    await this.saveMetadata()

    // Fire-and-forget: clean old indexes (vector + graph) and index new path.
    // This was previously defined but never called — a critical bug that left
    // stale vector chunks and graph nodes at the old path after a move.
    this.triggerReindexAfterMove(file, movedFile).catch((e) => {
      console.warn(`[moveFile] index sync failed (non-fatal):`, e)
    })

    return movedFile
  }

  /**
   * Sync vector + graph indexes after a document move.
   *
   * Strategy (lightweight, per-doc — avoids full-KB force reindex):
   *   1. Delete the OLD path's graph node (DELETE /graph/document)
   *   2. Delete the OLD path's vector chunks (DELETE /search/document)
   *   3. Index the NEW path (POST /search/index-document) — builds vector + graph
   *      and persists both vector_index & graph_index to the target KB's YAML.
   *
   * Cross-KB shared entities survive step 1 (graph_service.delete_document
   * only removes the doc's MENTIONED_IN edges + source_docs contribution).
   */
  private async triggerReindexAfterMove(sourceFile: FileResponse, movedFile: FileResponse): Promise<void> {
    try {
      const backendUrl = getDynamicBackendUrl()
      const sourceKbId = this.getKnowledgeBaseUuid(sourceFile.path)
      const targetKbId = this.getKnowledgeBaseUuid(movedFile.path)
      const oldDocPath = sourceFile.path
      const newDocPath = movedFile.path

      // 1. Clean old-path graph nodes (cross-KB shared entities preserved)
      if (sourceKbId || oldDocPath) {
        try {
          await backendFetch(backendUrl, `/api/v1/graph/document?doc_path=${encodeURIComponent(oldDocPath)}`, {
            method: 'DELETE',
          })
          console.log(`[moveFile] cleaned old graph node: ${oldDocPath}`)
        } catch (e) { console.warn('[moveFile] old graph cleanup failed (non-fatal):', e) }
      }

      // 2. Clean old-path vector chunks
      if (sourceKbId) {
        try {
          await backendFetch(backendUrl, `/api/v1/search/document?kb_id=${encodeURIComponent(sourceKbId)}&doc_path=${encodeURIComponent(oldDocPath)}`, {
            method: 'DELETE',
          })
          console.log(`[moveFile] cleaned old vector chunks: ${oldDocPath}`)
        } catch (e) { console.warn('[moveFile] old vector cleanup failed (non-fatal):', e) }
      }

      // 3. Index new path (vector + graph + metadata write-back to target YAML)
      // skip_graph=false：move 已删除旧路径的图谱节点，新路径必须立即重建图谱，
      // 否则图谱数据静默丢失（节点消失/标签边丢失）。
      // 标签由后端从目标 YAML 元数据回退读取，保证 HAS_TAG/RELATED 边恢复。
      if (targetKbId) {
        try {
          const resp = await backendFetch(backendUrl, `/api/v1/search/index-document`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              kb_id: targetKbId,
              doc_path: newDocPath,
              doc_name: movedFile.name,
              description: movedFile.description || '',
              skip_graph: false,
            }),
          })
          if (resp.ok) {
            const data = await resp.json()
            console.log(`[moveFile] indexed at new path: ${newDocPath} (ents=${data.graph_index?.entities ?? 0})`)
          }
        } catch (e) { console.warn('[moveFile] new path index failed (non-fatal):', e) }
      }
    } catch (err) {
      console.error('[moveFile] index sync after move failed (non-fatal):', err)
    }
  }

  /**
   * Index a document: vector embedding + knowledge graph construction + metadata write-back to .knowledge-base.yml.
   *
   * Design: each document ingestion/content-change API endpoint (upload/parse/save/updateContent)
   * completes file + metadata + YAML persistence, then calls index once. Moves handled separately by triggerReindexAfterMove.
   *
   * - Only indexes text files (.md/.markdown/.txt), skips non-text
   * - Non-blocking: fire-and-forget (fast upload response, YAML write-back after index auto-completes)
   * - Failure does not block main flow (doc already saved, index can be rebuilt manually later)
   */
  async indexDocument(file: FileResponse): Promise<void> {
    const ext = extname(file.name).toLowerCase()
    if (!['.md', '.markdown', '.txt'].includes(ext)) {
      return // Non-text files, skip index
    }
    // fire-and-forget -- does not block the caller
    this._doIndexDocument(file).catch((e) => {
      console.warn(`[indexDocument] failed for ${file.path} (non-fatal):`, e)
    })
  }

  private async _doIndexDocument(file: FileResponse): Promise<void> {
    const backendUrl = getDynamicBackendUrl()
    const kbId = this.getKnowledgeBaseUuid(file.path)
    if (!kbId) {
      console.warn(`[indexDocument] cannot resolve KB for ${file.path} — skip`)
      return
    }
    try {
      const resp = await backendFetch(backendUrl, `/api/v1/search/index-document`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          kb_id: kbId,
          doc_path: file.path,
          doc_name: file.name,
          description: file.description || '',
        }),
      })
      if (resp.ok) {
        const data = await resp.json()
        const gi = data.graph_index || {}
        console.log(`[indexDocument] ${file.path}: ents=${gi.entities ?? 0} rels=${gi.relations ?? 0} (vector+graph+metadata persisted)`)
      } else {
        console.warn(`[indexDocument] ${file.path}: backend returned ${resp.status}`)
      }
    } catch (e) {
      console.warn(`[indexDocument] ${file.path}: request failed (non-fatal):`, e)
    }
  }

  /**
   * Get a knowledge-base folder by its path id.
   */
  async getKnowledgeBaseById(kbId: string): Promise<FolderResponse | null> {
    const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()
    return this.metadata.folders.find(
      f => f.isKnowledgeBase && (norm(f.path) === norm(kbId) || f.id === kbId)
    ) || null
  }
}