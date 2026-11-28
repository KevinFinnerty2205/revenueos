import { renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  usePrivateDraftNavigationGuard,
  useRecordingNavigationGuard,
} from "@/lib/use-conversation-navigation-guard";

function clickLink(
  path: string,
  {
    target,
    download,
    onNavigate,
    ...mouse
  }: MouseEventInit & {
    target?: string;
    download?: boolean;
    onNavigate?: () => void;
  } = {},
) {
  const link = document.createElement("a");
  const label = document.createElement("span");
  link.href = path;
  if (target) link.target = target;
  if (download) link.download = "";
  link.appendChild(label);
  document.body.appendChild(link);
  let blocked = true;
  link.addEventListener("click", (event) => {
    blocked = event.defaultPrevented;
    if (!blocked) onNavigate?.();
    event.preventDefault();
  });
  const event = new MouseEvent("click", {
    bubbles: true,
    cancelable: true,
    ...mouse,
  });
  label.dispatchEvent(event);
  link.remove();
  return blocked;
}

function beforeUnload() {
  return window.dispatchEvent(new Event("beforeunload", { cancelable: true }));
}

describe("conversation navigation guards", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("protects same-tab workspace links and page exits until local audio settles", () => {
    const notice = vi.spyOn(window, "alert").mockImplementation(() => {});
    const { rerender, unmount } = renderHook(
      (blocked) => useRecordingNavigationGuard(blocked),
      { initialProps: true },
    );
    expect(clickLink("/conversations")).toBe(true);
    expect(notice).toHaveBeenCalledWith(
      expect.stringMatching(/finish recording and uploading/i),
    );
    expect(beforeUnload()).toBe(false);

    expect(clickLink("#companion-controls")).toBe(false);
    expect(clickLink("/conversations", { target: "_blank" })).toBe(false);
    expect(clickLink("/conversations", { metaKey: true })).toBe(false);

    rerender(false);
    expect(clickLink("/conversations")).toBe(false);
    expect(beforeUnload()).toBe(true);

    rerender(true);
    unmount();
    expect(clickLink("/conversations")).toBe(false);
    expect(notice).toHaveBeenCalledTimes(1);
  });

  it("lets the user decline or approve an ordinary link when private edits are unsaved", () => {
    vi.useFakeTimers();
    const confirm = vi
      .spyOn(window, "confirm")
      .mockReturnValueOnce(false)
      .mockReturnValue(true);
    const { rerender } = renderHook(
      (blocked) => usePrivateDraftNavigationGuard(blocked),
      { initialProps: true },
    );

    expect(clickLink("/conversations")).toBe(true);
    expect(confirm).toHaveBeenCalledWith(
      "Leave this page with unsaved private edits?",
    );
    expect(beforeUnload()).toBe(false);

    const approvedUnload = vi.fn(beforeUnload);
    expect(clickLink("/conversations", { onNavigate: approvedUnload })).toBe(
      false,
    );
    expect(approvedUnload.mock.results[0]?.value).toBe(true);
    expect(beforeUnload()).toBe(false);

    expect(clickLink("/conversations")).toBe(false);
    vi.runOnlyPendingTimers();
    expect(beforeUnload()).toBe(false);
    rerender(false);
    expect(clickLink("/conversations")).toBe(false);
    expect(beforeUnload()).toBe(true);
    expect(confirm).toHaveBeenCalledTimes(3);
  });

  it("leaves modified links, downloads, external links and same-page anchors native", () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    renderHook(() => usePrivateDraftNavigationGuard(true));

    expect(clickLink("/conversations", { ctrlKey: true })).toBe(false);
    expect(clickLink("/conversations", { metaKey: true })).toBe(false);
    expect(clickLink("/conversations", { target: "_blank" })).toBe(false);
    expect(clickLink("/conversations", { download: true })).toBe(false);
    expect(clickLink("https://example.com/other")).toBe(false);
    expect(clickLink("#private-notes")).toBe(false);
    expect(confirm).not.toHaveBeenCalled();
  });

  it("uses one recording alert when both guards apply and preserves the remaining guard on cleanup", () => {
    const unloadListener = vi.spyOn(window, "addEventListener");
    const clickListener = vi.spyOn(document, "addEventListener");
    const alert = vi.spyOn(window, "alert").mockImplementation(() => {});
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const draft = renderHook(() => usePrivateDraftNavigationGuard(true));
    const recording = renderHook(() => useRecordingNavigationGuard(true));

    expect(
      unloadListener.mock.calls.filter(([event]) => event === "beforeunload"),
    ).toHaveLength(1);
    expect(
      clickListener.mock.calls.filter(
        ([event, , capture]) => event === "click" && capture === true,
      ),
    ).toHaveLength(1);
    expect(clickLink("/conversations")).toBe(true);
    expect(alert).toHaveBeenCalledOnce();
    expect(confirm).not.toHaveBeenCalled();
    expect(beforeUnload()).toBe(false);

    recording.unmount();
    expect(clickLink("/conversations")).toBe(true);
    expect(alert).toHaveBeenCalledOnce();
    expect(confirm).toHaveBeenCalledOnce();
    expect(beforeUnload()).toBe(false);

    draft.unmount();
    expect(clickLink("/conversations")).toBe(false);
    expect(beforeUnload()).toBe(true);
  });

  it("keeps protecting private edits when another owner's guard is removed", () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const first = renderHook(() => usePrivateDraftNavigationGuard(true));
    const second = renderHook(() => usePrivateDraftNavigationGuard(true));

    expect(clickLink("/conversations")).toBe(true);
    expect(confirm).toHaveBeenCalledOnce();
    first.unmount();
    expect(clickLink("/conversations")).toBe(true);
    expect(confirm).toHaveBeenCalledTimes(2);
    expect(beforeUnload()).toBe(false);

    second.unmount();
    expect(clickLink("/conversations")).toBe(false);
    expect(beforeUnload()).toBe(true);
  });
});
