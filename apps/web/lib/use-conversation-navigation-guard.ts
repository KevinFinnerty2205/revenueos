import { useLayoutEffect } from "react";

const unfinishedRecordingNotice =
  "Finish recording and uploading, or cancel the recording in Notes & capture before leaving this page.";
const unsavedPrivateDraftPrompt = "Leave this page with unsaved private edits?";

type NavigationGuardKind = "recording" | "privateDraft";

interface NavigationGuardScope {
  active: Record<NavigationGuardKind, number>;
  stop: () => void;
}

const guardScopes = new WeakMap<Document, NavigationGuardScope>();

function startNavigationGuard(page: Window): NavigationGuardScope {
  const active = { recording: 0, privateDraft: 0 };
  let allowConfirmedUnload = false;
  let clearConfirmation: number | undefined;

  function warnBeforeUnload(event: BeforeUnloadEvent) {
    if (allowConfirmedUnload && active.recording === 0) {
      allowConfirmedUnload = false;
      return;
    }
    event.preventDefault();
    event.returnValue = "";
  }

  function protectWorkspaceLink(event: MouseEvent) {
    if (
      event.defaultPrevented ||
      event.button !== 0 ||
      event.altKey ||
      event.ctrlKey ||
      event.metaKey ||
      event.shiftKey ||
      !(event.target instanceof Element)
    ) {
      return;
    }

    const link = event.target.closest<HTMLAnchorElement>("a[href]");
    if (!link || link.hasAttribute("download")) return;
    if (link.target && link.target.toLowerCase() !== "_self") return;

    const { origin, pathname, search } = page.location;
    if (
      link.origin !== origin ||
      (link.pathname === pathname && link.search === search)
    ) {
      return;
    }

    if (active.recording === 0 && page.confirm(unsavedPrivateDraftPrompt)) {
      // A same-link document navigation may also trigger beforeunload.
      // Keep this approval only for the immediate exit.
      allowConfirmedUnload = true;
      page.clearTimeout(clearConfirmation);
      clearConfirmation = page.setTimeout(() => {
        allowConfirmedUnload = false;
      }, 0);
      return;
    }

    allowConfirmedUnload = false;
    event.preventDefault();
    event.stopPropagation();
    if (active.recording > 0) page.alert(unfinishedRecordingNotice);
  }

  page.addEventListener("beforeunload", warnBeforeUnload);
  page.document.addEventListener("click", protectWorkspaceLink, true);
  return {
    active,
    stop() {
      page.clearTimeout(clearConfirmation);
      page.removeEventListener("beforeunload", warnBeforeUnload);
      page.document.removeEventListener("click", protectWorkspaceLink, true);
    },
  };
}

function useNavigationGuard(kind: NavigationGuardKind, blocked: boolean) {
  useLayoutEffect(() => {
    if (!blocked) return;

    const pageDocument = window.document;
    const scope = guardScopes.get(pageDocument) ?? startNavigationGuard(window);
    guardScopes.set(pageDocument, scope);
    scope.active[kind] += 1;

    return () => {
      scope.active[kind] -= 1;
      if (scope.active.recording === 0 && scope.active.privateDraft === 0) {
        scope.stop();
        guardScopes.delete(pageDocument);
      }
    };
  }, [blocked, kind]);
}

export function useRecordingNavigationGuard(blocked: boolean) {
  useNavigationGuard("recording", blocked);
}

export function usePrivateDraftNavigationGuard(blocked: boolean) {
  useNavigationGuard("privateDraft", blocked);
}
