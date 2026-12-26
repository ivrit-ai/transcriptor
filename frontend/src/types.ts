export type LineStatus = 'eligible' | 'full' | 'done_by_you' | 'flagged'

export interface BBox {
  x: number
  y: number
  w: number
  h: number
}

export interface SessionLine {
  id: string
  line_index: number
  bbox: BBox
  status: LineStatus
  transcription_count: number
  your_text?: string
  prior_text?: string  // backend field name for the user's prior submission text
  prior_kind?: string
}

export interface SessionDTO {
  page_id: string
  image_url: string
  width_px: number
  height_px: number
  image_rotation: number
  page_label?: string | number
  lines: SessionLine[]
  // Higher-resolution "raw" source image, when available. Same aspect ratio
  // and rotation as image_url; line bbox/polygon coordinates are always in
  // image_url's pixel space, NOT the raw image's. null/absent -> no raw image,
  // fall back to image_url.
  raw_image_url?: string | null
}

export type FlagKind = 'cant_read' | 'bad_crop' | 'not_hebrew' | 'not_text' | 'other'
export type SubmitKind = 'text' | FlagKind

export interface LineStatusDTO {
  line_id: string
  status: LineStatus
  transcription_count: number
}

export interface PageDims {
  width_px: number
  height_px: number
}

// ── Admin DTOs ────────────────────────────────────────────────────────────────

export interface AdminStatsDTO {
  total_users: number
  active_today: number
  active_this_week: number
  total_transcriptions: number
  text_transcriptions: number
  overall_completion_pct: number
  total_words: number
}

export type UserRole = 'user' | 'curator' | 'admin'

export interface AdminUserDTO {
  user_id: string
  display_name: string
  email: string
  role: UserRole
  joined_at: string | null
  last_active: string | null
  total_submissions: number
  text_count: number
  cant_read_count: number
  flag_count: number
}

export interface AdminCoverageDTO {
  batch_id: string
  external_id: string
  total_pages: number
  total_lines: number
  lines_with_any: number
  lines_complete: number
  completion_pct: number
}

export interface AdminQueueDTO {
  total_lines: number
  lines_untouched: number
  lines_with_any: number
  lines_in_progress: number
  lines_complete: number
  pages_started: number
  pages_covered: number
  pages_complete: number
  batches_complete: number
}

// ── Dataset (admin page browser) DTOs ────────────────────────────────────────

export type PageStatusFilter = 'approved' | 'rejected' | 'unreviewed'

export type PageTranscriptionsFilter = 'transcribed' | 'not-transcribed'

// Independent, case-insensitive "contains" filters on the human-readable
// manuscript/page ids. Distinct from each other and from `status`.
export interface PageListFilters {
  batchId?: string
  pageId?: string
  batchExternalId?: string
  submitterEmail?: string
  // 'transcribed' -> pages with >=1 line that has >0 transcriptions;
  // 'not-transcribed' -> pages where every line has zero transcriptions.
  transcriptions?: PageTranscriptionsFilter
}

export interface AdminDatasetRowDTO {
  page_id: string
  page_external_id: string
  image_path: string
  approved: boolean
  approved_by: string | null
  rejected: boolean
  rejected_by: string | null
  updated_at: string | null
  batch_id: string
  batch_external_id: string
  source: string
}

export interface AdminDatasetDTO {
  items: AdminDatasetRowDTO[]
  page: number
  page_size: number
  total: number
  approved_count: number
  total_pages: number
}

export interface AdminTranscriptionDTO {
  user_id: string
  display_name: string
  email: string
  kind: string
  text: string | null
  created_at: string
  updated_at: string
}

export interface AdminBatchDTO {
  id: string
  external_id: string
  source: string
  license: string
}

export interface AdminPageDTO {
  id: string
  external_id: string
  document_name?: string
  image_path: string
  image_rotation?: number
  approved: boolean
  rejected: boolean
  total_lines: number
  annotated_lines: number
}

export interface AdminPageLineDTO {
  id: string
  external_id?: string
  line_index: number
  bbox: BBox
  polygon?: unknown
  transcription_count: number
  detection_confidence?: number | null
  transcriptions?: AdminTranscriptionDTO[]
}

export interface AdminPageLinesDTO {
  page_id: string
  external_id: string
  batch_external_id?: string
  document_name?: string
  image_url: string
  width_px: number
  height_px: number
  image_rotation: number
  approved: boolean
  rejected: boolean
  // 0-based position of this page within the full, unfiltered, stably
  // ordered dataset — used by CuratePageScreen to navigate prev/next across
  // the whole dataset regardless of which filtered list the user arrived from.
  rank: number
  dataset_total: number
  lines: AdminPageLineDTO[]
}

export interface AlignmentSuggestionDTO {
  rotation: number
  lines: Array<{
    bbox: BBox
    polygon: [number, number][]
  }>
}

export interface UpdatePageLinesBody {
  rotation?: number
  lines?: Array<{
    external_id: string
    line_index: number
    bbox: BBox
    polygon?: unknown
    detection_confidence?: number | null
    transcription_count?: number
  }>
  approved?: boolean
  rejected?: boolean
}

export interface UpdatePageLinesResponse {
  page_id: string
  image_rotation: number
  approved: boolean
  rejected: boolean
  line_ids: string[] | null
  // Parallel to line_ids: the stable external_id for each line, in the same
  // server-side order. Lets the client map server row ids back onto its own
  // lines by identity instead of by array position.
  line_external_ids: string[] | null
}

// ── User-reported problems ───────────────────────────────────────────────────

export interface ReportProblemBody {
  description: string
  line_id?: string
}

export interface AdminReportRowDTO {
  event_id: string
  created_at: string
  description: string | null
  user_id: string
  display_name: string
  email: string
  page_id: string | null
  page_external_id: string | null
  document_name: string | null
  batch_id: string | null
  batch_external_id: string | null
  line_id: string | null
  line_external_id: string | null
  line_index: number | null
}

export interface AdminReportsDTO {
  items: AdminReportRowDTO[]
  page: number
  page_size: number
  total: number
  total_pages: number
}

// ── Transcriptions list (admin "Transcriptions" tab) ─────────────────────────
//
// One row per Transcription (any kind), newest first. `batch_id` doubles as
// the "submission id" filter — a Batch is the manuscript-source group a page
// belongs to, the closest analog to a "submission" in this schema.

export interface TranscriptionListFilters {
  userEmail?: string
  batchId?: string
  pageId?: string
}

export interface AdminTranscriptionListRowDTO {
  transcription_id: string
  kind: string
  text: string | null
  created_at: string
  user_id: string
  display_name: string
  email: string
  line_id: string
  line_index: number
  line_external_id: string
  page_id: string
  page_external_id: string
  batch_id: string
  batch_external_id: string
}

export interface AdminTranscriptionListDTO {
  items: AdminTranscriptionListRowDTO[]
  page: number
  page_size: number
  total: number
  total_pages: number
}

// ── Import DTOs ───────────────────────────────────────────────────────────────

export type ImportMode = 'local-folder' | 'default-s3' | 'custom-s3'
export type ImportStatus = 'idle' | 'running' | 'completed' | 'failed'

export interface ImportStatusDTO {
  status: ImportStatus
  mode: ImportMode | null
  source: string | null
  license: string | null
  data_path: string | null
  clear_existing: boolean
  metadata_only: boolean
  backfill_raw_images: boolean
  started_at: string | null
  finished_at: string | null
  exit_code: number | null
  default_s3_available: boolean
}

export interface ImportStartBody {
  mode: ImportMode
  source: string
  license: string
  data_path?: string | null
  clear_existing: boolean
  metadata_only: boolean
  backfill_raw_images: boolean
  s3_key?: string | null
  s3_secret?: string | null
  s3_region?: string | null
}
