import { useState, useEffect, useCallback, useMemo, useRef, ChangeEvent } from "react";
import { useParams, useNavigate, useLocation } from "react-router-dom";
import { useMutation, useQuery } from "@tanstack/react-query";
import { queryKeys, queryClient } from "../queries";
import { api, ApiError } from "../api";
import type { AdminPageLinesDTO } from "../types";
import { rotateBbox, rotatePolygon } from "../utils/bbox";
import { AnnotationEditor } from "../components/AnnotationEditor";
import type { Annotation } from "../components/AnnotationEditor";
import { TopNav } from "../components/shared";
import css from "./CuratePageScreen.module.css";

function applyRotationToLines(
  lines: AdminPageLinesDTO["lines"],
  deltaRotation: number,
  imgW: number,
  imgH: number,
): AdminPageLinesDTO["lines"] {
  return lines.map((line) => ({
    ...line,
    bbox: rotateBbox(line.bbox, deltaRotation, imgW, imgH),
    polygon: rotatePolygon(line.polygon, deltaRotation, imgW, imgH),
  }));
}

const PAGE_SIZE = 20;

function alignmentErrorMessage(error: Error): string {
  if (error instanceof ApiError) {
    if (error.status === 503) return "Alignment suggestions are not configured.";
    if (error.status === 504) return "The alignment request timed out. Try again.";
    if (error.status === 422) return "Align did not detect any lines on this page.";
  }
  return "Could not get an alignment suggestion. Try again.";
}

// ── Component ───────────────────────────────────────────────────────────────

export function CuratePageScreen() {
  const { pageId } = useParams<{ pageId: string }>();
  if (!pageId) return <div className={css.page}>Invalid page ID</div>;
  return <CuratePage key={pageId} pageId={pageId} />;
}

function CuratePage({ pageId }: { pageId: string }) {
  const navigate = useNavigate();
  const location = useLocation();

  const navState =
    (location.state as {
      listSearch?: string;
    } | null) ?? null;

  const [error, setError] = useState<string | null>(null);
  const [currentRotation, setCurrentRotation] = useState(0);
  const [approved, setApproved] = useState(false);
  const [rejected, setRejected] = useState(false);
  const [localLines, setLocalLines] = useState<
    AdminPageLinesDTO["lines"] | null
  >(null);
  const [saving, setSaving] = useState(false);

  const [hoveredLineIndex, setHoveredLineIndex] = useState<number | null>(null);
  const [annotationDirty, setAnnotationDirty] = useState(false);
  const [rotateImageOnly, setRotateImageOnly] = useState(false);
  const [alignmentDraft, setAlignmentDraft] = useState(false);
  const suggestAlignButton = useRef<HTMLButtonElement>(null);
  const acceptAndNextButton = useRef<HTMLButtonElement>(null);
  const alignment = useMutation({
    mutationFn: () => api.suggestAlignment(pageId),
  });
  const preview = !annotationDirty && !saving ? alignment.data : undefined;

  const {
    data: serverData,
    isLoading,
    isError,
  } = useQuery({
    queryKey: queryKeys.pageLines(pageId ?? ""),
    queryFn: () => api.getPageLines(pageId!),
    staleTime: 30_000,
    enabled: !!pageId,
  });

  useEffect(() => {
    if (serverData && !alignmentDraft) {
      setCurrentRotation(serverData.image_rotation);
      setApproved(serverData.approved);
      setRejected(serverData.rejected);
      setLocalLines(serverData.lines);
    }
  }, [serverData, alignmentDraft]);

  const actualLines = localLines ?? serverData?.lines ?? [];
  const page = serverData;
  const imgW = page?.width_px ?? 1;
  const imgH = page?.height_px ?? 1;

  // `listSearch` is the full query string CurateListScreen had when the
  // curator opened this page (filters, status, selected row) — used only to
  // restore that list state on "← Back To List" / Escape. It has no bearing
  // on Prev/Next below, which always walk the full, unfiltered dataset via
  // `serverData.rank`/`dataset_total`.
  const listSearch = navState?.listSearch ?? "";

  // ── Build annotations for AnnotationEditor ─────────────────────────────

  const annotations: Annotation[] = useMemo(
    () => (preview?.lines ?? actualLines).map((line) => ({
      bbox: line.bbox,
      polygon: line.polygon,
    })),
    [actualLines, preview],
  );

  // ── Sorted lines for panel ────────────────────────────────────────────────

  const sortedLines = useMemo(
    () => [...actualLines].sort((a, b) => a.line_index - b.line_index),
    [actualLines],
  );

  // ── Annotation hover/click callbacks ────────────────────────────────────

  const handleAnnotationHover = useCallback((index: number | null) => {
    setHoveredLineIndex(index);
  }, []);

  const handleAnnotationClick = useCallback((_index: number) => {
    // Click handling can be extended later
  }, []);

  /**
   * Normalize a polygon value from the editor (flat `[x1,y1,x2,y2,…]` array)
   * to the `[[x,y],…]` tuple format that `rotatePolygon` expects.
   * Already-tuple or object-format arrays pass through unchanged.
   */
  function normalizePolygon(poly: unknown): unknown {
    if (!Array.isArray(poly) || poly.length === 0) return poly;
    // Already tuple format: [[x,y], ...]
    if (Array.isArray(poly[0])) return poly;
    // Already object format: [{x,y}, ...]
    if (
      poly[0] != null &&
      typeof poly[0] === "object" &&
      "x" in (poly[0] as object)
    )
      return poly;
    // Flat number array → convert to [[x,y], ...]
    if (poly.every((v: unknown) => typeof v === "number")) {
      const tuples: number[][] = [];
      for (let k = 0; k + 1 < poly.length; k += 2) {
        tuples.push([poly[k] as number, poly[k + 1] as number]);
      }
      return tuples;
    }
    return poly;
  }

  // ── Save ──────────────────────────────────────────────────────────────────

  const doSave = useCallback(
    async (
      opts: {
        approved: boolean;
        rejected: boolean;
        rotation: number;
        onSaved?: () => void | Promise<void>;
      },
      explicitLines?: AdminPageLinesDTO["lines"],
    ) => {
      if (!page) return;
      // Guard - UI should not allow this
      if (opts.approved && opts.rejected) {
        setError("Cannot approve and reject at the same time");
        return;
      }
      setError(null);
      setSaving(true);
      try {
        const rotationChanged = opts.rotation !== page.image_rotation;
        const approvedChanged = opts.approved !== page.approved;
        const rejectedChanged = opts.rejected !== page.rejected;
        // Use explicit lines if provided (from annotation editor save),
        // otherwise check whether localLines was set by editor/rotation.
        const linesForSave =
          explicitLines ?? (localLines !== null ? actualLines : null);
        const linesChanged = linesForSave !== null;

        if (!rotationChanged && !approvedChanged && !rejectedChanged && !linesChanged) {
          await opts.onSaved?.();
          return;
        }

        const body: Parameters<typeof api.updatePageLines>[1] = {};

        // Always send lines when rotation changed OR lines were edited.
        if (rotationChanged || linesChanged) {
          body.rotation = opts.rotation;
          body.lines = linesForSave!.map((l) => ({
            external_id: l.external_id ?? l.id,
            line_index: l.line_index,
            bbox: l.bbox,
            polygon: l.polygon,
            detection_confidence: l.detection_confidence,
            transcription_count: l.transcription_count,
          }));
        }

        if (rejectedChanged) {
          body.rejected = opts.rejected;
        }
        if (approvedChanged) {
          body.approved = opts.approved;
        }

        const result = await api.updatePageLines(pageId, body);
        if (result) {
          // Match server-assigned row ids back onto our lines by stable
          // external_id. The backend returns id/external_id pairs built from
          // its own (visually sorted) result list, so we never have to assume
          // that our send order equals the server's sort order.
          const extIds = result.line_external_ids;
          const ids = result.line_ids;
          const idByExternalId =
            extIds && ids && extIds.length === ids.length && extIds.length === linesForSave!.length
              ? new Map(extIds.map((ext, idx) => [ext, ids[idx]]))
              : null;
          const nextLines = idByExternalId
            ? linesForSave!.map((line) => ({
                ...line,
                id: idByExternalId.get(line.external_id ?? "") ?? line.id,
              }))
            : linesForSave!;
          setApproved(result.approved);
          setRejected(result.rejected);
          setCurrentRotation(result.image_rotation);
          setLocalLines(nextLines);
          setAlignmentDraft(false);

          // Update pageLines cache
          queryClient.setQueryData(
            queryKeys.pageLines(pageId),
            (prev: typeof serverData) =>
              prev
                ? {
                    ...prev,
                    image_rotation: result.image_rotation,
                    approved: result.approved,
                    rejected: result.rejected,
                    lines: nextLines,
                  }
                : prev,
          );

          // Invalidate all pages-list queries (every page/filter combo) so
          // CurateListScreen gets fresh data on return.
          queryClient.invalidateQueries({ queryKey: ["pages"] });
          await opts.onSaved?.();
        }
      } catch (e) {
        console.error(e);
        setError(e instanceof Error ? e.message : "Unknown error");
      } finally {
        setSaving(false);
      }
    },
    [page, pageId, localLines, actualLines],
  );

  const handleSave = useCallback(() => {
    if (annotationDirty || preview || saving) return;
    doSave({ approved, rejected, rotation: currentRotation });
  }, [doSave, approved, rejected, currentRotation, annotationDirty, preview, saving]);

  const handleSaveAnnotations = useCallback(
    (saved: Annotation[]) => {
      const nextLines: typeof actualLines = [];

      for (let i = 0; i < saved.length; i++) {
        const a = saved[i];
        const status = a._status ?? "clean";

        if (status === "deleted") continue;

        if (status === "new") {
          // Created annotation → new line with confidence 1. The client temp
          // id doubles as a stable external_id so a follow-up save (even a
          // no-op resend) re-matches the same DB row instead of minting a
          // fresh identity.
          const tempId = `new-${Date.now()}-${i}`;
          nextLines.push({
            id: tempId,
            external_id: tempId,
            line_index: 0, // will be re-indexed below
            bbox: a.bbox,
            polygon: normalizePolygon(a.polygon),
            transcription_count: 0,
            detection_confidence: 1,
          });
        } else {
          // 'clean' or 'dirty' → keep/update existing line
          const origLine = actualLines[i];
          if (origLine) {
            nextLines.push(
              status === "dirty"
                ? {
                    ...origLine,
                    bbox: a.bbox,
                    polygon: normalizePolygon(a.polygon),
                  }
                : origLine,
            );
          }
        }
      }

      // Re-index line_index sequentially
      const reindexed = nextLines.map((line, i) => ({
        ...line,
        line_index: i,
      }));
      setLocalLines(reindexed);
      if (!alignmentDraft) {
        doSave({ approved, rejected, rotation: currentRotation }, reindexed);
      }
    },
    [actualLines, doSave, approved, rejected, currentRotation, alignmentDraft],
  );

  // ── Rotation ──────────────────────────────────────────────────────────────

  const rotateBy = useCallback(
    (deltaRotation: number) => {
      if (!page || preview) return;
      if (!rotateImageOnly) {
        const coordW = currentRotation % 180 === 0 ? imgW : imgH;
        const coordH = currentRotation % 180 === 0 ? imgH : imgW;
        setLocalLines((lines) =>
          lines
            ? applyRotationToLines(lines, deltaRotation, coordW, coordH)
            : lines,
        );
      }
      setCurrentRotation((r) => (((r + deltaRotation) % 360) + 360) % 360);
    },
    [page, currentRotation, imgW, imgH, rotateImageOnly, preview],
  );

  const rotateLeft = useCallback(() => {
    rotateBy(-90);
  }, [rotateBy]);

  const rotateRight = useCallback(() => {
    rotateBy(90);
  }, [rotateBy]);

  const rotate180 = useCallback(() => {
    rotateBy(180);
  }, [rotateBy]);

  // ── Navigation ────────────────────────────────────────────────────────────
  //
  // Prev/Next always walk the full, unfiltered dataset by absolute rank
  // (0-based position in the stable (batch_external_id, page_external_id)
  // order — see `admin_page_lines` on the backend). This is what makes
  // boundary-crossing correct: incrementing/decrementing `rank` and fetching
  // whichever server page contains it is pure arithmetic, never an
  // array-bounds scan confined to a single already-loaded page.

  const goToRank = useCallback(
    async (targetRank: number) => {
      if (!page) return;
      const total = page.dataset_total;
      if (targetRank < 0 || targetRank >= total) return;

      const targetServerPage = Math.floor(targetRank / PAGE_SIZE) + 1;
      const targetLocalIdx = targetRank % PAGE_SIZE;

      const targetPageData = await queryClient.fetchQuery({
        queryKey: queryKeys.pages(targetServerPage, PAGE_SIZE, []),
        queryFn: () => api.getPages(targetServerPage, PAGE_SIZE, []),
      });
      const targetItem = targetPageData?.items[targetLocalIdx];
      if (!targetItem) return;

      navigate(`/curate/${targetItem.page_id}`, {
        state: { listSearch },
      });
    },
    [page, navigate, listSearch],
  );

  const goPrev = useCallback(() => {
    if (!page) return;
    goToRank(page.rank - 1);
  }, [page, goToRank]);

  const goNext = useCallback(() => {
    if (!page) return;
    return goToRank(page.rank + 1);
  }, [page, goToRank]);

  const acceptAlignment = async (action?: "save" | "save-and-approve" | "save-and-approve-and-next") => {
    if (!preview) return;
    const idPrefix = `align-${crypto.randomUUID()}`;
    const lines = preview.lines.map((line, lineIndex) => ({
      ...line,
      id: `${idPrefix}-${lineIndex}`,
      external_id: `${idPrefix}-${lineIndex}`,
      line_index: lineIndex,
      transcription_count: 0,
    }));
    setCurrentRotation(preview.rotation);
    setLocalLines(lines);
    setHoveredLineIndex(null);
    setAlignmentDraft(true);
    alignment.reset();
    if (!action) return;

    const approvePage = action !== "save";
    await doSave({
      rotation: preview.rotation,
      approved: approvePage || approved,
      rejected: !approvePage && rejected,
      onSaved: action === "save-and-approve-and-next" ? goNext : undefined,
    }, lines);
  };

  const approveSaveNext = useCallback(async () => {
    if (annotationDirty || preview || saving) return;
    await doSave({ approved: true, rejected: false, rotation: currentRotation, onSaved: goNext });
  }, [doSave, currentRotation, goNext, annotationDirty, preview, saving]);

  const markApproved = useCallback((e: ChangeEvent<HTMLInputElement>) => {
    setApproved(e.target.checked);
    if (e.target.checked && rejected) {
      setRejected(false);
    }
  }, [rejected]);
  const markRejected = useCallback((e: ChangeEvent<HTMLInputElement>) => {
    setRejected(e.target.checked);
    if (e.target.checked && approved) {
      setApproved(false);
    }
  },[approved])

  // ── Keyboard ──────────────────────────────────────────────────────────────

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (
        e.target instanceof HTMLInputElement ||
        e.target instanceof HTMLTextAreaElement
      )
        return;

      switch (e.key) {
        case "a":
        case "A":
          if (e.repeat || e.ctrlKey || e.metaKey || e.altKey || e.defaultPrevented) return;
          if (e.target instanceof HTMLElement && e.target.isContentEditable) return;
          e.preventDefault();
          (acceptAndNextButton.current ?? suggestAlignButton.current)?.click();
          break;
        case "7":
          e.preventDefault();
          rotateLeft();
          break;
        case "9":
          e.preventDefault();
          rotateRight();
          break;
        case "2":
          e.preventDefault();
          rotate180();
          break;
        case "v":
        case "V":
          e.preventDefault();
          setApproved((a) => !a);
          if (rejected) {
            setRejected(false);
          }
          break;
        case "x":
        case "X":
          e.preventDefault();
          setRejected((r) => !r);
          if (approved) {
            setApproved(false);
          }
          break;
        case "s":
        case "S":
          e.preventDefault();
          handleSave();
          break;
        case "Escape":
          e.preventDefault();
          navigate(`/curate${listSearch}`);
          break;
        case "ArrowLeft":
          e.preventDefault();
          goPrev();
          break;
        case "ArrowRight":
          e.preventDefault();
          goNext();
          break;
      }
      if (e.key === "Enter" && e.shiftKey) {
        e.preventDefault();
        approveSaveNext();
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [
    rotateLeft,
    rotateRight,
    rotate180,
    handleSave,
    navigate,
    listSearch,
    goPrev,
    goNext,
    approveSaveNext,
    annotationDirty,
    approved,
    rejected,
  ]);

  // ── Render ────────────────────────────────────────────────────────────────

  const hasChanges =
    currentRotation !== (page?.image_rotation ?? 0) ||
    approved !== (page?.approved ?? false) ||
    localLines !== null ||
    annotationDirty;

  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100vh" }}>
      <TopNav active="curate" />
      <div
        className={css.page}
        style={{ height: "auto", flex: 1, minHeight: 0 }}
      >
        {/* ── Left panel ────────────────────────────────────────────────── */}
        <div className={css.leftPanel}>
          {page && (
            <div className={css.details}>
              <div className={css.detailRow}>
                <span className={css.detailLabel}>Batch</span>
                <span className={css.detailValue}>
                  {page.batch_external_id ?? "—"}
                </span>
              </div>
              <div className={css.detailRow}>
                <span className={css.detailLabel}>Page ID</span>
                <span className={css.detailValue}>{page.external_id}</span>
              </div>
              <div className={css.detailRow}>
                <span className={css.detailLabel}>Document</span>
                <span className={css.detailValue}>
                  {page.document_name ?? "—"}
                </span>
              </div>
            </div>
          )}

          {/* Page details skeleton */}
          {!page && isLoading && (
            <div className={css.details}>
              <div className={css.detailRow}>
                <span className={css.detailLabel}>Batch</span>
                <span className={css.detailValue}>…</span>
              </div>
              <div className={css.detailRow}>
                <span className={css.detailLabel}>Page ID</span>
                <span className={css.detailValue}>…</span>
              </div>
              <div className={css.detailRow}>
                <span className={css.detailLabel}>Document</span>
                <span className={css.detailValue}>…</span>
              </div>
            </div>
          )}

          <div className={css.actions}>
            <div className={css.actionsSection}>
              <div className={css.actionsTitle}>Rotation</div>
              <div className={css.btnRow}>
                <button
                  type="button"
                  className={css.actionBtn}
                  onClick={rotateLeft}
                  disabled={rotateImageOnly || !!preview}
                  title={rotateImageOnly ? "Disabled in image-only mode — use 180°" : "Rotate 90° left  [7]"}
                >
                  ↺ 90° <span className={css.keyHint}>7</span>
                </button>
                <button
                  type="button"
                  className={css.actionBtn}
                  onClick={rotateRight}
                  disabled={rotateImageOnly || !!preview}
                  title={rotateImageOnly ? "Disabled in image-only mode — use 180°" : "Rotate 90° right  [9]"}
                >
                  ↻ 90° <span className={css.keyHint}>9</span>
                </button>
                <button
                  type="button"
                  className={css.actionBtn}
                  onClick={rotate180}
                  disabled={!!preview}
                  title="Rotate 180°  [2]"
                >
                  ↻ 180° <span className={css.keyHint}>2</span>
                </button>
              </div>
              <label className={css.checkLabel}>
                <input
                  type="checkbox"
                  checked={rotateImageOnly}
                  onChange={(e) => setRotateImageOnly(e.target.checked)}
                />
                Rotate image only
              </label>
            </div>

            <div className={css.actionsSection}>
              <button
                type="button"
                className={css.actionBtn}
                ref={suggestAlignButton}
                aria-keyshortcuts="A"
                onClick={() => alignment.mutate()}
                disabled={!page || alignment.isPending || !!alignment.data || annotationDirty || saving}
              >
                {alignment.isPending ? "Getting alignment…" : "Suggest Align"}{" "}
                <span className={css.keyHint} aria-hidden="true">A</span>
              </button>
              {alignment.isPending && (
                <div role="status" className={css.alignmentHint}>
                  First time after a while without using this button takes about 30-50 seconds to
                  complete. patience. Followup clicks will be much faster (2-5 seconds).
                </div>
              )}
              {alignment.isError && (
                <div role="alert" className={css.status}>
                  {alignmentErrorMessage(alignment.error)}
                </div>
              )}
              {alignment.data && !preview && annotationDirty && (
                <div className={css.status}>
                  Finish or cancel your current annotation edits to view the suggestion.
                </div>
              )}
              {preview && (
                <>
                  <div className={css.status}>
                    Preview: {preview.rotation}° clockwise, {preview.lines.length} lines.
                  </div>
                  <div className={css.btnRow}>
                    <button type="button" className={css.actionBtn} onClick={() => acceptAlignment()}>
                      Accept & Edit
                    </button>
                    <button type="button" className={css.actionBtn} onClick={() => acceptAlignment("save")}>
                      Accept & Save
                    </button>
                    <button type="button" className={css.actionBtn} onClick={() => acceptAlignment("save-and-approve")}>
                      Accept, Save & Approve
                    </button>
                    <button type="button" className={css.actionBtn} onClick={() => alignment.reset()}>
                      Dismiss
                    </button>
                  </div>
                  <button
                    type="button"
                    className={`${css.actionBtn} ${css.saveBtn}`}
                    ref={acceptAndNextButton}
                    aria-keyshortcuts="A"
                    onClick={() => acceptAlignment("save-and-approve-and-next")}
                    autoFocus
                  >
                    Accept, Save, Approve & Next{" "}
                    <span className={css.keyHint} aria-hidden="true">A</span>
                  </button>
                </>
              )}
              {(preview || alignmentDraft) && page?.lines.some((line) => line.transcription_count > 0) && (
                <div className={css.annotationDirtyWarning}>
                  Saving the replacement lines will remove the previous lines’ transcriptions.
                </div>
              )}
              {alignmentDraft && !preview && (
                <div className={css.status}>
                  Suggestion applied to draft. You can edit the lines before saving the page.
                </div>
              )}
            </div>

            <div className={css.actionsSection}>
              <label className={`${css.checkLabel} ${css.positive}`}>
                <input
                  type="checkbox"
                  checked={approved}
                  onChange={markApproved}
                />
                Approved <span className={css.keyHint}>V</span>
              </label>
              <label className={`${css.checkLabel} ${css.negative}`}>
                <input
                  type="checkbox"
                  checked={rejected}
                  onChange={markRejected}
                />
                Rejected <span className={css.keyHint}>X</span>
              </label>
            </div>

            <div className={css.actionsSection}>
              <button
                type="button"
                className={`${css.actionBtn} ${css.saveBtn}`}
                onClick={handleSave}
                disabled={!hasChanges || saving || annotationDirty || !!preview}
              >
                {saving ? "Saving…" : "Save"}{" "}
                <span className={css.keyHint}>S</span>
              </button>
            </div>

            {annotationDirty && (
              <div className={css.annotationDirtyWarning}>
                Annotation editor has unsaved changes — save or cancel them
                before saving the page.
              </div>
            )}

            <div className={css.actionsSection}>
              <button
                type="button"
                className={css.actionBtn}
                onClick={approveSaveNext}
                disabled={annotationDirty || saving || !!preview}
                title="Approve, Save & Next  [Shift+Enter]"
              >
                Approve, Save & Next <span className={css.keyHint}>⇧⏎</span>
              </button>
            </div>

            <div className={css.actionsSection}>
              <div className={css.btnRow}>
                <button
                  type="button"
                  className={css.actionBtn}
                  onClick={goPrev}
                  disabled={!page || page.rank <= 0}
                >
                  ← Prev <span className={css.keyHint}>←</span>
                </button>
                <button
                  type="button"
                  className={css.actionBtn}
                  onClick={goNext}
                  disabled={!page || page.rank >= page.dataset_total - 1}
                >
                  Next → <span className={css.keyHint}>→</span>
                </button>
              </div>
            </div>

            <div className={css.actionsSection}>
              <button
                type="button"
                className={css.backBtn}
                onClick={() => navigate(`/curate${listSearch}`)}
              >
                ← Back To List <span className={css.keyHint}>Esc</span>
              </button>
            </div>
          </div>

          {error && (
            <div className={css.status}>{error}</div>
          )}
        </div>

        {/* ── Lines panel ──────────────────────────────────────────────── */}
        <div className={css.linesPanel}>
          <div className={css.linesPanelHeader}>Lines</div>
          <div className={css.linesPanelList}>
            {preview ? <div className={css.linesPanelRow}>Showing suggested lines</div> : sortedLines.map((line) => {
              const origIndex = actualLines.indexOf(line);
              return (
                <div
                  key={line.id}
                  className={`${css.linesPanelRow} ${hoveredLineIndex === origIndex ? css.linesPanelRowActive : ""}`}
                  onMouseEnter={() => setHoveredLineIndex(origIndex)}
                  onMouseLeave={() => setHoveredLineIndex(null)}
                >
                  <span className={css.linesPanelIndex}>{line.line_index}</span>
                  <span className={css.linesPanelConf}>
                    {line.detection_confidence != null
                      ? line.detection_confidence.toFixed(2)
                      : "—"}
                  </span>
                </div>
              );
            })}
          </div>
        </div>

        {/* ── Right panel ────────────────────────────────────────────────── */}
        <div className={css.rightPanel}>
          {isLoading && <div className={css.status}>Loading page data…</div>}
          {isError && (
            <div className={css.status}>Failed to load page data.</div>
          )}

          {page && (
            <AnnotationEditor
              key={preview ? "alignment-preview" : "curation"}
              imageUrl={page.image_url}
              imageWidth={imgW}
              imageHeight={imgH}
              imageRotation={preview?.rotation ?? currentRotation}
              annotations={annotations}
              highlightedIndex={preview ? null : hoveredLineIndex}
              onAnnotationHover={preview ? undefined : handleAnnotationHover}
              onAnnotationClick={handleAnnotationClick}
              onSaveAnnotations={handleSaveAnnotations}
              onDirtyChanged={setAnnotationDirty}
              readOnly={!!preview || (saving && alignmentDraft)}
            />
          )}
        </div>
      </div>
    </div>
  );
}
