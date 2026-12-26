import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api";
import type { AnnotationEditorProps } from "../components/AnnotationEditor";
import { queryClient } from "../queries";
import type { AlignmentSuggestionDTO } from "../types";
import { CuratePageScreen } from "./CuratePageScreen";

vi.mock("../components/shared", () => ({ TopNav: () => null }));
vi.mock("../components/AnnotationEditor", () => ({
  AnnotationEditor: ({ annotations, imageRotation, readOnly, onSaveAnnotations }: AnnotationEditorProps) => (
    <div>
      <output aria-label="Displayed rotation">{imageRotation}</output>
      {!readOnly && (
        <button onClick={() => onSaveAnnotations?.(
          annotations.map((line) => ({ ...line, _status: "dirty", bbox: { ...line.bbox, h: 22 } })),
        )}>
          Finish annotation edits
        </button>
      )}
    </div>
  ),
}));

const suggestion: AlignmentSuggestionDTO = {
  rotation: 90,
  lines: [{
    bbox: { x: 80, y: 15, w: 210, h: 20 },
    polygon: [[80, 15], [290, 15], [290, 35], [80, 35]],
  }],
};

afterEach(() => {
  queryClient.clear();
  vi.restoreAllMocks();
});

function renderCurator() {
  vi.spyOn(api, "getPageLines").mockImplementation(async (pageId) => ({
    page_id: pageId,
    external_id: pageId,
    image_url: "/images/page-1.jpg",
    width_px: 800,
    height_px: 1200,
    image_rotation: 180,
    approved: false,
    rejected: false,
    rank: pageId === "page-1" ? 0 : 1,
    dataset_total: 2,
    lines: [],
  }));
  const getPages = vi.spyOn(api, "getPages").mockResolvedValue({
    items: ["page-1", "page-2"].map((pageId) => ({
      page_id: pageId,
      page_external_id: pageId,
      image_path: "",
      approved: false,
      approved_by: null,
      rejected: false,
      rejected_by: null,
      updated_at: null,
      batch_id: "batch-1",
      batch_external_id: "batch-1",
      source: "",
    })),
    page: 1,
    page_size: 20,
    total: 2,
    approved_count: 0,
    total_pages: 1,
  });
  const suggest = vi.spyOn(api, "suggestAlignment").mockResolvedValue(suggestion);
  const save = vi.spyOn(api, "updatePageLines").mockImplementation(async (pageId, body) => ({
    page_id: pageId,
    image_rotation: body.rotation ?? 0,
    approved: body.approved ?? false,
    rejected: false,
    line_ids: ["line-1"],
    line_external_ids: body.lines?.map((line) => line.external_id) ?? null,
  }));

  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/curate/page-1"]}>
        <Routes>
          <Route path="/curate/:pageId" element={<CuratePageScreen />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );

  return { getPages, suggest, save };
}

it("previews, dismisses, and stages an editable suggestion before saving", async () => {
  const { suggest, save } = renderCurator();
  const suggestButton = screen.getByRole("button", { name: "Suggest Align" });
  await waitFor(() => expect(suggestButton).not.toBeDisabled());
  fireEvent.click(suggestButton);
  fireEvent.click(await screen.findByRole("button", { name: "Dismiss" }));
  await waitFor(() => expect(screen.getByLabelText("Displayed rotation")).toHaveTextContent("180"));
  expect(save).not.toHaveBeenCalled();

  fireEvent.click(suggestButton);
  const accept = await screen.findByRole("button", { name: "Accept & Edit" });
  expect(suggest).toHaveBeenLastCalledWith("page-1");
  expect(screen.getByLabelText("Displayed rotation")).toHaveTextContent("90");
  expect(screen.queryByRole("button", { name: "Finish annotation edits" })).toBeNull();
  fireEvent.click(accept);
  fireEvent.click(await screen.findByRole("button", { name: "Finish annotation edits" }));
  expect(save).not.toHaveBeenCalled();
  expect(screen.getByRole("checkbox", { name: /^Approved/ })).not.toBeChecked();

  fireEvent.click(screen.getByRole("button", { name: "Save S" }));
  await waitFor(() => expect(save).toHaveBeenCalledOnce());
  expect(save).toHaveBeenCalledWith("page-1", {
    rotation: 90,
    lines: [expect.objectContaining({
      bbox: { ...suggestion.lines[0].bbox, h: 22 },
      polygon: suggestion.lines[0].polygon,
    })],
  });
});

it.each([
  { label: "Accept & Save", approve: false, next: false },
  { label: "Accept, Save & Approve", approve: true, next: false },
  { label: "Accept, Save, Approve & Next", approve: true, next: true },
])("$label saves the suggestion with the selected page action", async ({ label, approve, next }) => {
  const { getPages, save } = renderCurator();
  const suggestButton = screen.getByRole("button", { name: "Suggest Align" });
  await waitFor(() => expect(suggestButton).not.toBeDisabled());
  fireEvent.click(suggestButton);

  const button = await screen.findByRole("button", { name: label });
  if (next) expect(button).toHaveFocus();
  fireEvent.click(button);

  await waitFor(() => expect(screen.queryByRole("button", { name: label })).toBeNull());
  expect(save).toHaveBeenCalledOnce();
  expect(save).toHaveBeenCalledWith("page-1", {
    rotation: 90,
    lines: [expect.objectContaining(suggestion.lines[0])],
    ...(approve ? { approved: true } : {}),
  });
  if (next) {
    expect(await screen.findByText("page-2")).toBeInTheDocument();
  } else {
    expect(getPages).not.toHaveBeenCalled();
    expect(screen.getByText("page-1")).toBeInTheDocument();
  }
});

it("keeps the accepted draft on the same page if the default save fails", async () => {
  const { getPages, save } = renderCurator();
  save.mockRejectedValueOnce(new Error("Save failed"));
  const suggestButton = screen.getByRole("button", { name: "Suggest Align" });
  await waitFor(() => expect(suggestButton).not.toBeDisabled());
  fireEvent.click(suggestButton);
  fireEvent.click(await screen.findByRole("button", { name: "Accept, Save, Approve & Next" }));

  expect(await screen.findByText("Save failed")).toBeInTheDocument();
  expect(screen.getByText("page-1")).toBeInTheDocument();
  expect(screen.getByLabelText("Displayed rotation")).toHaveTextContent("90");
  expect(screen.getByRole("button", { name: "Finish annotation edits" })).toBeEnabled();
  expect(getPages).not.toHaveBeenCalled();
});

it("uses A to suggest, accept and advance, then suggest on the next page", async () => {
  const { suggest, save } = renderCurator();
  let finishSuggestion!: (result: AlignmentSuggestionDTO) => void;
  suggest.mockImplementationOnce(() => new Promise((resolve) => {
    finishSuggestion = resolve;
  }));

  const suggestButton = screen.getByRole("button", { name: "Suggest Align" });
  await waitFor(() => expect(suggestButton).toBeEnabled());
  fireEvent.keyDown(window, { key: "a", ctrlKey: true });
  expect(suggest).not.toHaveBeenCalled();

  fireEvent.keyDown(window, { key: "a" });
  expect(await screen.findByRole("status", { name: "" })).toHaveTextContent(
    "First time after a while without using this button takes about 30-50 seconds to complete. patience. Followup clicks will be much faster (2-5 seconds).",
  );
  fireEvent.keyDown(window, { key: "a" });
  expect(suggest).toHaveBeenCalledOnce();
  expect(suggest).toHaveBeenLastCalledWith("page-1");

  finishSuggestion(suggestion);
  const acceptAndNext = await screen.findByRole("button", { name: "Accept, Save, Approve & Next" });
  expect(screen.queryByText(/first time after a while/i)).not.toBeInTheDocument();
  fireEvent.keyDown(acceptAndNext, { key: "a", repeat: true });
  expect(save).not.toHaveBeenCalled();
  fireEvent.keyDown(acceptAndNext, { key: "a" });
  expect(await screen.findByText("page-2")).toBeInTheDocument();
  expect(save).toHaveBeenCalledWith("page-1", expect.objectContaining({ approved: true }));

  fireEvent.keyDown(window, { key: "a" });
  await waitFor(() => expect(suggest).toHaveBeenLastCalledWith("page-2"));
});
