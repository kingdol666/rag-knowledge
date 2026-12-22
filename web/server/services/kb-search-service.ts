import { readFile } from 'fs/promises'
import { existsSync } from 'fs'
import { join, normalize, isAbsolute, resolve } from 'path'
import * as yaml from 'js-yaml'
import { getTreeStorageAbsolutePath } from '~/server/utils/runtime-paths'
import type {
  KnowledgeBaseYaml,
  KnowledgeBaseDocument,
} from '~/types/knowledge-base-yaml'

/**
 * Read-only knowledge-base search service.
 *
 * Reads the on-disk index files (.tree-fs.json + .knowledge-base.yml) directly,
 * so it adds zero load to the FastAPI backend. The kbId used everywhere here is
 * the knowledge-base folder's `path` (== yaml's knowledge_base.id == the value
 * TreeFileSystemService.getKnowledgeBaseId returns).
 */

interface TreeFsFile {
  name: string
  parentId: string | null
  path: string
  fileType?: string
  fileSize?: number
}
interface TreeFsFolder {
  id: string
  name: string
  description?: string
  parentId: string | null
  path: string
  documentCount?: number
  isKnowledgeBase?: boolean
}
interface TreeFsMetadata {
  folders: TreeFsFolder[]
  files: TreeFsFile[]
}

export interface KbCatalogEntry {
  kbId: string
  name: string
  description: string
  documentCount: number
  path: string
  parentId: string | null
}

export interface KbSearchHit {
  kbId: string
  kbName: string
  docName: string
  description: string
  path: string
  score: number
}

export interface KbDocumentContent {
  content: string
  totalLines: number
  truncated: boolean
  totalChars: number
  returnedChars: number
}

export class KbSearchService {
  private basePath: string

  constructor(basePath?: string) {
    this.basePath = basePath || getTreeStorageAbsolutePath()
  }

  /** All knowledge bases (including sub-KBs). */
  async getCatalog(): Promise<KbCatalogEntry[]> {
    const meta = await this.readTreeFs()
    const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()

    // Legacy .tree-fs.json snapshots can contain duplicate entries for the
    // same KB id/path (one rich, one with a null name). Keep one entry per id
    // so direct /api/kb/catalog callers never see duplicate/nameless rows.
    const dedupFolders = new Map<string, TreeFsFolder>()
    for (const folder of meta.folders) {
      if (!folder.isKnowledgeBase) continue
      const key = folder.id || norm(folder.path)
      const prev = dedupFolders.get(key)
      if (!prev) {
        dedupFolders.set(key, folder)
        continue
      }
      const prevScore = (prev.name ? 2 : 0) + (prev.description ? 1 : 0)
      const nextScore = (folder.name ? 2 : 0) + (folder.description ? 1 : 0)
      if (nextScore > prevScore) dedupFolders.set(key, folder)
    }
    const kbFolders = [...dedupFolders.values()]

    // Build a set of all descendant folder IDs for each KB folder.
    // This recursively includes sub-KBs and regular sub-folders so that
    // documentCount reflects ALL documents in the KB tree, not just direct
    // children. Previously the count only matched direct children, which
    // under-counted KBs with sub-KB or nested folder structures.
    const descendantIds = new Map<string, Set<string>>()
    const descendantPaths = new Map<string, Set<string>>()
    for (const folder of kbFolders) {
      const ids = new Set<string>([folder.id])
      const paths = new Set<string>([norm(folder.path), norm(folder.id)])
      // Iterative expansion: walk all folders to find descendants
      let prevSize = 0
      while (prevSize !== ids.size) {
        prevSize = ids.size
        for (const f of meta.folders) {
          if (f.parentId && ids.has(f.parentId)) {
            ids.add(f.id)
            paths.add(norm(f.path))
            paths.add(norm(f.id))
          }
        }
      }
      descendantIds.set(folder.id, ids)
      descendantPaths.set(folder.id, paths)
    }

    return kbFolders
      .map((f) => {
        const allIds = descendantIds.get(f.id) || new Set([f.id])
        const allPaths = descendantPaths.get(f.id) || new Set([norm(f.path), norm(f.id)])
        const liveCount = meta.files.filter((file) => {
          if (!file.parentId) return false
          if (allIds.has(file.parentId)) return true
          return allPaths.has(norm(file.parentId))
        }).length
        return {
          kbId: f.id,
          // Legacy .tree-fs.json rows can omit the folder name; fall back to
          // the path leaf so the UI selector never shows a raw UUID.
          name: f.name || f.path.split(/[\\/]/).filter(Boolean).pop() || f.id,
          description: f.description || '',
          documentCount: liveCount,
          path: f.path,
          parentId: f.parentId ?? null,
        }
      })
  }

  /** Top-level knowledge bases (parentId is null). */
  async getTopLevelCatalog(): Promise<KbCatalogEntry[]> {
    const all = await this.getCatalog()
    return all.filter((kb) => !kb.parentId)
  }

  /** Sub-knowledge bases under a given parent KB. */
  async getSubCatalog(parentKbId: string): Promise<KbCatalogEntry[]> {
    const all = await this.getCatalog()
    return all.filter((kb) => kb.parentId === parentKbId)
  }

  /**
   * Resolve a requested kb_id against the catalog (RAG-03 scope receipt).
   * Matches by kbId or by normalized path (the same rule searchAll applies to
   * restrict the scan). Returns `resolved: false` when the scope does not exist.
   */
  async resolveKbScope(kbId: string): Promise<{ kb_id: string; resolved: boolean; kb: KbCatalogEntry | null }> {
    const want = (kbId || '').trim()
    if (!want) return { kb_id: '', resolved: true, kb: null }
    const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()
    const wantNorm = norm(want)
    const kb = (await this.getCatalog()).find((entry) =>
      entry.kbId === want || norm(entry.path) === wantNorm ||
      norm(entry.path).startsWith(`${wantNorm}/`)) || null
    return { kb_id: want, resolved: Boolean(kb), kb }
  }

  /**
   * Cross-KB metadata keyword search. Searches ONLY document name and description
   * (NOT the full document body). Score: name match > description match.
   * Returns top-K hits. Pure metadata — does NOT read or scan document content.
   *
   * `kbId` (optional) restricts the scan to that knowledge base and its
   * descendant KBs. Without it the scan covers the whole library, which lets
   * large unrelated shelves push a target document out of the top-K.
   */
  async searchAll(query: string, topK = 10, kbId?: string): Promise<KbSearchHit[]> {
    const q = query.trim().toLowerCase()
    if (!q) return []

    let catalog = await this.getCatalog()
    if (kbId && kbId.trim()) {
      const want = kbId.trim()
      const norm = (p: string) => p.replace(/\\/g, '/').toLowerCase()
      const wantNorm = norm(want)
      // 该 KB 自身 + 路径以它为前缀的所有后代 KB
      catalog = catalog.filter((kb) =>
        kb.kbId === want || norm(kb.path) === wantNorm ||
        norm(kb.path).startsWith(`${wantNorm}/`))
    }

    const hits: KbSearchHit[] = []

    for (const kb of catalog) {
      const docs = await this.readKbDocuments(kb.path)
      for (const doc of docs) {
        const score = this.scoreDocument(doc, q)
        if (score > 0) {
          hits.push({
            kbId: kb.kbId,
            kbName: kb.name,
            docName: doc.name,
            description: doc.description || '',
            path: doc.path,
            score,
          })
        }
      }
    }

    hits.sort((a, b) => b.score - a.score)
    return hits.slice(0, topK)
  }

  /** Full document list of one knowledge base (`kbId` can be UUID or folder path). */
  async getKbDocuments(kbId: string): Promise<KnowledgeBaseDocument[]> {
    return this.readKbDocuments(kbId)
  }

  /**
   * Read a markdown document, optionally paginated. `path` may be relative to
   * the tree-fs root or absolute; `..` escapes outside the root are rejected.
   */
  async readDocument(
    path: string,
    offset = 0,
    limit = 200,
    maxChars = 20000,
  ): Promise<KbDocumentContent> {
    const absPath = this.resolveSafePath(path)
    if (!existsSync(absPath)) {
      const err = new Error('Document not found')
      ;(err as any).statusCode = 404
      throw err
    }

    const raw = await readFile(absPath, 'utf-8')
    const allLines = raw.split(/\r?\n/)
    const totalLines = allLines.length

    const start = Math.max(0, offset)
    const end = limit > 0 ? start + limit : totalLines
    let slice = allLines.slice(start, end).join('\n')

    let truncated = false
    if (maxChars > 0 && slice.length > maxChars) {
      slice = slice.slice(0, maxChars)
      truncated = true
    }
    if (end < totalLines) truncated = true

    return { content: slice, totalLines, truncated,
             totalChars: raw.length, returnedChars: slice.length }
  }

  // ---- internals -----------------------------------------------------------

  private async readTreeFs(): Promise<TreeFsMetadata> {
    const p = join(this.basePath, '.tree-fs.json')
    if (!existsSync(p)) return { folders: [], files: [] }
    const content = await readFile(p, 'utf-8')
    try {
      return JSON.parse(content) as TreeFsMetadata
    } catch {
      return { folders: [], files: [] }
    }
  }

  private async readKbDocuments(kbId: string): Promise<KnowledgeBaseDocument[]> {
    const meta = await this.readTreeFs()
    const folder = meta.folders.find(
      (f) => f.isKnowledgeBase && (f.id === kbId || f.path === kbId)
    )
    const folderPath = folder?.path ?? kbId
    const ymlPath = join(this.basePath, folderPath, '.knowledge-base.yml')
    if (!existsSync(ymlPath)) return []
    try {
      const content = await readFile(ymlPath, 'utf-8')
      const data = yaml.load(content) as KnowledgeBaseYaml | null
      return data?.documents ?? []
    } catch {
      return []
    }
  }

  /** Tokenize a query into searchable terms.
   *  - Latin/space-separated words: split on whitespace/punctuation.
   *  - CJK (no word boundaries): emit 2-char bigrams so multi-char queries match
   *    documents whose name/description contain those characters as substrings.
   *  Keeps this metadata-only search useful for multi-term and CJK queries while
   *  still never touching document bodies (content retrieval is GHR v2
   *  kb_hier_search; this scan is one internal metadata signal for its route). */
  private tokenizeQuery(q: string): string[] {
    const tokens: string[] = []
    // Latin runs ≥2 chars
    const latin = q.match(/[a-z0-9]{2,}/gi)
    if (latin) tokens.push(...latin.map((t) => t.toLowerCase()))
    // CJK runs → 2-char bigrams (covers 中日韩 without a dictionary/segmenter)
    const cjkRuns = q.match(/[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]{2,}/g)
    if (cjkRuns) {
      for (const run of cjkRuns) {
        for (let i = 0; i < run.length - 1; i++) tokens.push(run.slice(i, i + 2))
      }
    }
    return tokens.filter((t) => t.length >= 2)
  }

  private scoreDocument(doc: KnowledgeBaseDocument, q: string): number {
    const name = (doc.name || '').toLowerCase()
    const desc = (doc.description || '').toLowerCase()
    let score = 0
    // Highest signal: the full query appears as one contiguous phrase.
    if (name.includes(q)) score += 10
    if (desc.includes(q)) score += 5
    // Per-token matching so multi-term / CJK queries still hit when the terms
    // appear as separate substrings in name/description.
    const tokens = this.tokenizeQuery(q)
    if (tokens.length > 1) {
      for (const t of tokens) {
        if (name.includes(t)) score += 3
        if (desc.includes(t)) score += 1
      }
    }
    return score
  }

  /** Resolve `path` under the storage root; reject escapes. */
  private resolveSafePath(path: string): string {
    const root = normalize(this.basePath)
    const abs = isAbsolute(path) ? normalize(path) : normalize(join(root, path))
    const resolved = resolve(abs)
    if (!resolved.toLowerCase().startsWith(root.toLowerCase())) {
      const err = new Error('Path is outside the knowledge-base root')
      ;(err as any).statusCode = 403
      throw err
    }
    return resolved
  }
}

let instance: KbSearchService | null = null
export function getKbSearchService(): KbSearchService {
  if (!instance) instance = new KbSearchService()
  return instance
}