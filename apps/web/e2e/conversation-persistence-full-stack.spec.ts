import {
  expect,
  test,
  type APIRequestContext,
  type Browser,
  type BrowserContext,
  type Page,
  type Response,
} from "@playwright/test";
import type {
  Company,
  ConversationWorkspaceResponse,
  DeliveryPreferenceResponse,
  Interaction,
  Meeting,
  RecordingSession,
  RecordingTranscription,
} from "@revenueos/shared";

const apiBaseUrl = process.env.FULL_STACK_API_URL ?? "http://localhost:8000";

test.use({
  launchOptions: {
    args: [
      "--use-fake-device-for-media-stream",
      "--use-fake-ui-for-media-stream",
    ],
  },
});

async function createMeetingBackedConversation(
  request: APIRequestContext,
  companyId?: string,
): Promise<Meeting> {
  const response = await request.post(`${apiBaseUrl}/api/v1/meetings`, {
    data: {
      title: `Private-note persistence ${crypto.randomUUID()}`,
      description: "Synthetic full-stack persistence acceptance fixture.",
      meetingDate: new Date(Date.now() + 60 * 60 * 1_000).toISOString(),
      meetingType: "in_person",
      status: "scheduled",
      companyId,
      participants: [],
    },
  });
  expect(response.status()).toBe(201);
  return (await response.json()) as Meeting;
}

async function scrubWorkspaceAndDeleteMeeting(
  request: APIRequestContext,
  meeting: Pick<Meeting, "id" | "interactionId">,
): Promise<void> {
  const workspaceUrl = `${apiBaseUrl}/api/v1/interactions/${meeting.interactionId}/personal-workspace`;
  const workspaceResponse = await request.get(workspaceUrl);
  expect(workspaceResponse.ok()).toBeTruthy();
  const workspace =
    (await workspaceResponse.json()) as ConversationWorkspaceResponse;

  if (workspace.exists) {
    const scrubResponse = await request.put(workspaceUrl, {
      data: {
        expectedLockVersion: workspace.lockVersion,
        liveNotes: null,
        enhancedNotes: null,
        followUpDraft: null,
        followUpReviewed: false,
        generationFingerprint: null,
        importFromBrowser: false,
      },
    });
    expect(scrubResponse.ok()).toBeTruthy();
  }

  const deleteResponse = await request.delete(
    `${apiBaseUrl}/api/v1/meetings/${meeting.id}`,
  );
  expect(deleteResponse.status()).toBe(204);
}

test("an interrupted private follow-up save recovers from the linked account without sending", async ({
  page,
  request,
}) => {
  const accounts: Company[] = [];
  let meeting: Meeting | null = null;
  const savedDraft = "Previously reviewed wording for the synthetic account.";
  const editedDraft = "Private account draft after the pilot conversation.";
  const writes: string[] = [];
  const suffix = crypto.randomUUID();

  try {
    for (const title of ["Follow-up pilot account", "Other pilot account"]) {
      const created = await request.post(`${apiBaseUrl}/api/v1/companies`, {
        data: { name: `${title} ${suffix}` },
      });
      expect(created.status()).toBe(201);
      accounts.push((await created.json()) as Company);
    }
    const [account, otherAccount] = accounts;
    if (!account || !otherAccount)
      throw new Error("Both synthetic accounts are required.");
    meeting = await createMeetingBackedConversation(request, account.id);
    expect(meeting.companyId).toBe(account.id);
    const completed = await request.patch(
      `${apiBaseUrl}/api/v1/meetings/${meeting.id}`,
      {
        data: { status: "completed" },
      },
    );
    expect(completed.ok()).toBeTruthy();

    const workspacePath = `/api/v1/interactions/${meeting.interactionId}/personal-workspace`;
    const workspaceUrl = `${apiBaseUrl}${workspacePath}`;
    const initial = await request.get(workspaceUrl);
    expect(initial.ok()).toBeTruthy();
    const seeded = await request.put(workspaceUrl, {
      data: {
        expectedLockVersion: (
          (await initial.json()) as ConversationWorkspaceResponse
        ).lockVersion,
        followUpDraft: savedDraft,
        followUpReviewed: true,
      },
    });
    expect(seeded.ok()).toBeTruthy();

    const accountUrl = `/conversations/accounts/${account.id}`;
    const conversationUrl = `/conversations/${meeting.interactionId}`;
    page.on("request", (observed) => {
      if (
        observed.url().startsWith(`${apiBaseUrl}/api/v1/`) &&
        !["GET", "OPTIONS", "HEAD"].includes(observed.method())
      ) {
        writes.push(`${observed.method()} ${new URL(observed.url()).pathname}`);
      }
    });
    await page.goto(accountUrl);
    const card = page
      .getByRole("article")
      .filter({ has: page.getByRole("link", { name: meeting.title }) });
    await card.getByRole("link", { name: "Open notes and follow-up" }).click();
    const draft = page.getByLabel("Private follow-up draft");
    await expect(draft).toHaveValue(savedDraft);
    await expect(page.getByText("Review status: Reviewed")).toBeVisible();
    await expect(
      page.getByRole("link", { name: "Back to conversations" }),
    ).toHaveAttribute("href", accountUrl);

    await draft.click();
    await draft.fill(editedDraft);
    const backPrompt = page.waitForEvent("dialog", { timeout: 10_000 });
    const backAttempt = page.evaluate(() => window.history.back());
    const browserWarning = await backPrompt;
    try {
      expect(browserWarning.type()).toBe("beforeunload");
    } finally {
      await browserWarning.dismiss();
    }
    await backAttempt;
    await expect(page).toHaveURL(`${conversationUrl}#debrief`);
    await expect(draft).toHaveValue(editedDraft);
    expect(writes).toEqual([]);

    await page.route(workspaceUrl, async (route) => {
      if (route.request().method() !== "PUT") {
        await route.continue();
        return;
      }
      const committedSave = await route.fetch();
      expect(committedSave.ok()).toBeTruthy();
      await route.abort("failed");
    });
    await page.getByRole("button", { name: "Save follow-up draft" }).click();
    await expect(page.getByText(/could not reach the service/i)).toBeVisible();
    await expect(draft).toHaveValue(editedDraft);
    const committed = await request.get(workspaceUrl);
    expect(committed.ok()).toBeTruthy();
    expect(await committed.json()).toMatchObject({
      interactionId: meeting.interactionId,
      organisationId: account.organisationId,
      followUpDraft: editedDraft,
      followUpReviewed: false,
    });

    const leavePrompt = page.waitForEvent("dialog");
    const leave = page
      .getByRole("link", { name: "Back to conversations" })
      .click();
    const confirmLeave = await leavePrompt;
    await confirmLeave.accept();
    await leave;
    await expect(page).toHaveURL(accountUrl);
    await page.goto(`/conversations/accounts/${otherAccount.id}`);
    await expect(
      page.getByRole("heading", { name: otherAccount.name }),
    ).toBeVisible();
    await expect(
      page.getByRole("heading", {
        name: "No account conversations yet",
        exact: true,
      }),
    ).toBeVisible();
    await expect(page.getByRole("link", { name: meeting.title })).toHaveCount(
      0,
    );
    await expect(page.getByText(editedDraft, { exact: true })).toHaveCount(0);

    await page.goto(accountUrl);
    await card.getByRole("link", { name: "Open notes and follow-up" }).click();
    await expect(draft).toHaveValue(editedDraft);
    await expect(page.getByText("Review status: Needs review")).toBeVisible();
    await expect(
      page.getByRole("link", { name: "Back to conversations" }),
    ).toHaveAttribute("href", accountUrl);
    expect(writes).toEqual([`PUT ${workspacePath}`]);
  } finally {
    if (meeting) {
      const unlinked = await request.patch(
        `${apiBaseUrl}/api/v1/meetings/${meeting.id}`,
        { data: { companyId: null } },
      );
      expect(unlinked.ok()).toBeTruthy();
      await scrubWorkspaceAndDeleteMeeting(request, meeting);
    }
    for (const account of accounts) {
      const removed = await request.delete(
        `${apiBaseUrl}/api/v1/companies/${account.id}`,
      );
      expect(removed.status()).toBe(204);
    }
  }
});

test("briefing preferences survive a new browser context through the real API and PostgreSQL", async ({
  browser,
  request,
}) => {
  const originalResponse = await request.get(
    `${apiBaseUrl}/api/v1/daily/preferences`,
  );
  expect(originalResponse.ok()).toBeTruthy();
  const original =
    (await originalResponse.json()) as DeliveryPreferenceResponse;
  const changedMinutes = original.preMeetingMinutes === 75 ? 76 : 75;
  let persisted: DeliveryPreferenceResponse | null = null;

  try {
    const firstContext = await browser.newContext();
    const firstPage = await firstContext.newPage();
    await firstPage.goto("/settings");
    const firstLeadTime = firstPage.getByLabel("Briefing lead time (minutes)");
    await expect(firstLeadTime).toHaveValue(
      String(original.preMeetingMinutes),
      {
        timeout: 20_000,
      },
    );
    await firstLeadTime.fill(String(changedMinutes));
    await firstLeadTime.press("Tab");
    const saveResponsePromise = firstPage.waitForResponse(
      (response) =>
        new URL(response.url()).pathname === "/api/v1/daily/preferences" &&
        response.request().method() === "PUT",
    );
    await firstPage.getByRole("button", { name: "Save preferences" }).click();
    const saveResponse = await saveResponsePromise;
    expect(saveResponse.ok()).toBeTruthy();
    const saved = (await saveResponse.json()) as DeliveryPreferenceResponse;
    expect(saved.preMeetingMinutes).toBe(changedMinutes);
    await expect(
      firstPage.getByText(/Preferences saved privately/i),
    ).toBeVisible();
    await firstContext.close();

    await expect
      .poll(
        async () => {
          const persistedResponse = await request.get(
            `${apiBaseUrl}/api/v1/daily/preferences`,
          );
          if (!persistedResponse.ok()) return null;
          const candidate =
            (await persistedResponse.json()) as DeliveryPreferenceResponse;
          return candidate.preMeetingMinutes;
        },
        {
          message: "the API to expose the committed preference update",
          timeout: 5_000,
        },
      )
      .toBe(changedMinutes);
    const persistedResponse = await request.get(
      `${apiBaseUrl}/api/v1/daily/preferences`,
    );
    expect(persistedResponse.ok()).toBeTruthy();
    persisted = (await persistedResponse.json()) as DeliveryPreferenceResponse;
    expect(persisted.lockVersion).toBe(original.lockVersion + 1);

    const secondContext = await browser.newContext();
    const secondPage = await secondContext.newPage();
    await secondPage.goto("/settings");
    await expect(
      secondPage.getByLabel("Briefing lead time (minutes)"),
    ).toHaveValue(String(changedMinutes), { timeout: 20_000 });
    await secondContext.close();
  } finally {
    if (persisted) {
      const restoreResponse = await request.put(
        `${apiBaseUrl}/api/v1/daily/preferences`,
        {
          data: {
            expectedLockVersion: persisted.lockVersion,
            timezone: original.timezone,
            morningDigestEnabled: original.morningDigestEnabled,
            morningDigestTime: original.morningDigestTime,
            preMeetingEnabled: original.preMeetingEnabled,
            preMeetingMinutes: original.preMeetingMinutes,
            importFromBrowser: false,
          },
        },
      );
      expect(restoreResponse.ok()).toBeTruthy();
    }
  }
});

test("private notes support a reviewed stale-browser merge without replacing newer private drafts", async ({
  browser,
  request,
}) => {
  let meeting: Meeting | null = null;
  let firstContext: BrowserContext | null = null;
  let secondContext: BrowserContext | null = null;

  try {
    meeting = await createMeetingBackedConversation(request);
    const workspacePath = `/api/v1/interactions/${meeting.interactionId}/personal-workspace`;
    const workspaceUrl = `${apiBaseUrl}${workspacePath}`;
    const initialResponse = await request.get(workspaceUrl);
    expect(initialResponse.ok()).toBeTruthy();
    const initial =
      (await initialResponse.json()) as ConversationWorkspaceResponse;
    expect(initial).toMatchObject({ exists: false, lockVersion: 0 });

    [firstContext, secondContext] = await Promise.all([
      browser.newContext(),
      browser.newContext(),
    ]);
    const firstPage = await firstContext.newPage();
    const secondPage = await secondContext.newPage();
    const conversationUrl = `/conversations/${meeting.interactionId}?view=capture`;
    await Promise.all([
      firstPage.goto(conversationUrl),
      secondPage.goto(conversationUrl),
    ]);

    const firstNotes = firstPage.getByLabel("Private live notes");
    const secondNotes = secondPage.getByLabel("Private live notes");
    await expect(firstNotes).toBeEditable({ timeout: 20_000 });
    await expect(secondNotes).toBeEditable({ timeout: 20_000 });
    await expect(firstNotes).toHaveValue("");
    await expect(secondNotes).toHaveValue("");

    const committedText = "  Committed note from the first browser session.\n";
    const staleLocalText =
      "Unsaved local note from the stale second browser session.";
    await firstNotes.fill(committedText);
    await secondNotes.fill(staleLocalText);

    const firstSaveResponsePromise = firstPage.waitForResponse(
      (response) =>
        new URL(response.url()).pathname === workspacePath &&
        response.request().method() === "PUT",
    );
    await firstPage
      .getByRole("button", { name: "Save private notes", exact: true })
      .click();
    const firstSaveResponse = await firstSaveResponsePromise;
    expect(firstSaveResponse.ok()).toBeTruthy();
    const saved =
      (await firstSaveResponse.json()) as ConversationWorkspaceResponse;
    expect(saved).toMatchObject({
      exists: true,
      liveNotes: committedText,
      lockVersion: 1,
    });
    await expect(
      firstPage.getByText("Private notes saved.", { exact: true }),
    ).toBeVisible();

    const newerEnhancedNotes =
      "Enhanced notes saved after the stale browser loaded.";
    const newerFollowUpDraft =
      "Private follow-up saved after the stale browser loaded.";
    const unrelatedUpdateResponse = await request.put(workspaceUrl, {
      data: {
        expectedLockVersion: saved.lockVersion,
        liveNotes: committedText,
        enhancedNotes: newerEnhancedNotes,
        followUpDraft: newerFollowUpDraft,
        followUpReviewed: true,
        generationFingerprint: saved.generationFingerprint,
        importFromBrowser: false,
      },
    });
    expect(unrelatedUpdateResponse.ok()).toBeTruthy();
    const latestBeforeConflict =
      (await unrelatedUpdateResponse.json()) as ConversationWorkspaceResponse;
    expect(latestBeforeConflict).toMatchObject({
      liveNotes: committedText,
      enhancedNotes: newerEnhancedNotes,
      followUpDraft: newerFollowUpDraft,
      followUpReviewed: true,
      lockVersion: saved.lockVersion + 1,
    });

    const staleSaveResponsePromise = secondPage.waitForResponse(
      (response) =>
        new URL(response.url()).pathname === workspacePath &&
        response.request().method() === "PUT",
    );
    await secondPage
      .getByRole("button", { name: "Save private notes", exact: true })
      .click();
    const staleSaveResponse = await staleSaveResponsePromise;
    expect(staleSaveResponse.status()).toBe(409);
    expect(await staleSaveResponse.json()).toMatchObject({
      code: "conversation_workspace_conflict",
    });
    await expect(secondNotes).toHaveValue(staleLocalText);
    await expect(
      secondPage.getByRole("heading", {
        name: "Private notes changed in another session",
        exact: true,
      }),
    ).toBeVisible();
    await expect(
      secondPage.getByLabel("Latest saved private note"),
    ).toHaveValue(committedText, { timeout: 20_000 });
    await expect(
      secondPage.getByRole("button", {
        name: "Use latest saved note",
        exact: true,
      }),
    ).toBeVisible();
    await secondPage.screenshot({
      path: "../../docs/07-sprints/assets/conversation-note-conflict-recovery.png",
      fullPage: true,
    });

    const authoritativeBeforeResolution = await request.get(workspaceUrl);
    expect(authoritativeBeforeResolution.ok()).toBeTruthy();
    expect(await authoritativeBeforeResolution.json()).toMatchObject({
      liveNotes: committedText,
      enhancedNotes: newerEnhancedNotes,
      followUpDraft: newerFollowUpDraft,
      followUpReviewed: true,
      lockVersion: latestBeforeConflict.lockVersion,
    });

    const reviewedText = `${committedText}\n${staleLocalText}`;
    await secondNotes.fill(reviewedText);
    await expect(secondNotes).toHaveValue(reviewedText);
    const reviewedSaveResponsePromise = secondPage.waitForResponse(
      (response) =>
        new URL(response.url()).pathname === workspacePath &&
        response.request().method() === "PUT" &&
        response.status() === 200,
    );
    await secondPage
      .getByRole("button", { name: "Save reviewed note", exact: true })
      .click();
    const reviewedSaveResponse = await reviewedSaveResponsePromise;
    const reviewed =
      (await reviewedSaveResponse.json()) as ConversationWorkspaceResponse;
    expect(reviewed).toMatchObject({
      liveNotes: reviewedText,
      enhancedNotes: newerEnhancedNotes,
      followUpDraft: newerFollowUpDraft,
      followUpReviewed: true,
      lockVersion: latestBeforeConflict.lockVersion + 1,
    });
    await expect(
      secondPage.getByText("Private notes saved.", { exact: true }),
    ).toBeVisible();
    await expect(
      secondPage.getByRole("heading", {
        name: "Private notes changed in another session",
        exact: true,
      }),
    ).toBeHidden();
    await expect(secondNotes).toHaveValue(reviewedText);

    await secondPage.reload();
    await expect(secondPage.getByLabel("Private live notes")).toHaveValue(
      reviewedText,
      { timeout: 20_000 },
    );

    const persistedResponse = await request.get(workspaceUrl);
    expect(persistedResponse.ok()).toBeTruthy();
    const persisted =
      (await persistedResponse.json()) as ConversationWorkspaceResponse;
    expect(persisted).toMatchObject({
      exists: true,
      liveNotes: reviewedText,
      enhancedNotes: newerEnhancedNotes,
      followUpDraft: newerFollowUpDraft,
      followUpReviewed: true,
      lockVersion: reviewed.lockVersion,
    });
  } finally {
    await firstContext?.close();
    await secondContext?.close();
    if (meeting) await scrubWorkspaceAndDeleteMeeting(request, meeting);
  }
});

test("private-note search finds only conversation metadata through the real API and PostgreSQL", async ({
  page,
  request,
}) => {
  let meeting: Meeting | null = null;

  try {
    meeting = await createMeetingBackedConversation(request);
    const workspaceUrl = `${apiBaseUrl}/api/v1/interactions/${meeting.interactionId}/personal-workspace`;
    const searchToken = `owner-note-search-${crypto.randomUUID()}`;
    const privateSentinel = `private-note-sentinel-${crypto.randomUUID()}`;
    const savedResponse = await request.put(workspaceUrl, {
      data: {
        expectedLockVersion: 0,
        liveNotes: `Remember ${searchToken} before the next conversation.`,
        enhancedNotes: privateSentinel,
        followUpDraft: null,
        followUpReviewed: false,
        generationFingerprint: null,
        importFromBrowser: false,
      },
    });
    expect(savedResponse.ok()).toBeTruthy();

    await page.goto("/assistant");
    const searchResponsePromise = page.waitForResponse((response) => {
      const url = new URL(response.url());
      return (
        url.pathname === "/api/v1/interactions" &&
        url.searchParams.get("search") === searchToken &&
        response.request().method() === "GET"
      );
    });
    await page
      .getByRole("searchbox", { name: "Search your workspace" })
      .fill(searchToken);
    await page.getByRole("button", { name: "Search" }).click();

    const searchResponse = await searchResponsePromise;
    expect(searchResponse.ok()).toBeTruthy();
    const responseText = await searchResponse.text();
    expect(responseText).not.toContain(privateSentinel);
    expect(responseText).not.toContain("liveNotes");
    expect(responseText).not.toContain("enhancedNotes");
    expect(responseText).not.toContain("followUpDraft");

    const result = page.getByRole("link", { name: new RegExp(meeting.title) });
    await expect(result).toHaveAttribute(
      "href",
      `/conversations/${meeting.interactionId}`,
    );
    expect(await page.locator("body").innerText()).not.toContain(
      privateSentinel,
    );
  } finally {
    if (meeting) await scrubWorkspaceAndDeleteMeeting(request, meeting);
  }
});

const inPersonRecordingReview = {
  name: "in-person",
  interactionType: "face_to_face_meeting",
  meetingType: "in_person",
  start: "Start interaction",
  capture: "Record interaction",
  record: "Start recording",
  end: "End interaction",
} as const;

const recordingReviewCases = [
  {
    name: "online",
    interactionType: "online_meeting",
    meetingType: "remote",
    start: "Start meeting",
    capture: "Capture meeting audio",
    record: "Start microphone capture",
    end: "End meeting",
  },
  inPersonRecordingReview,
] as const;

for (const scenario of recordingReviewCases) {
  test(`a CRM-free ${scenario.name} recording becomes a private and reviewable follow-up`, async ({
    browser,
    page,
    request,
  }) => {
    await verifyRecordingReview({ browser, page, request }, scenario);
  });
}

test("a first account meeting recovers its recording and respects later deletion in review", async ({
  browser,
  page,
  request,
}) => {
  await verifyRecordingReview(
    { browser, page, request },
    {
      ...inPersonRecordingReview,
      firstAccountMeeting: true,
    },
  );
});

async function verifyRecordingReview(
  {
    browser,
    page,
    request,
  }: { browser: Browser; page: Page; request: APIRequestContext },
  scenario: (typeof recordingReviewCases)[number] & {
    firstAccountMeeting?: true;
  },
) {
  test.setTimeout(90_000);
  page.setDefaultTimeout(15_000);
  const noticeUrl = `${apiBaseUrl}/api/v1/beta/data-notice`;
  const notice = await request.get(noticeUrl);
  expect(notice.ok()).toBeTruthy();
  expect(await notice.json()).toMatchObject({
    providerMode: "mock",
    externalProcessingEnabled: false,
  });
  const acknowledged = await request.post(`${noticeUrl}/acknowledgements`, {
    data: { acknowledged: true },
  });
  expect(acknowledged.ok()).toBeTruthy();

  let account: Company | null = null;
  let conversation: Interaction | null = null;
  let recording: RecordingSession | null = null;
  let recoveryView: BrowserContext | null = null;
  let independentView: BrowserContext | null = null;
  const originalNote = `Private reminder ${crypto.randomUUID()}.\nKeep this wording.`;
  const title = `Synthetic ${scenario.name} conversation ${crypto.randomUUID()}`;

  try {
    if (scenario.firstAccountMeeting) {
      const createdAccount = await request.post(
        `${apiBaseUrl}/api/v1/companies`,
        {
          data: { name: `First meeting rehearsal ${crypto.randomUUID()}` },
        },
      );
      expect(createdAccount.status()).toBe(201);
      account = (await createdAccount.json()) as Company;
    }
    const accountUrl = account ? `/conversations/accounts/${account.id}` : null;
    const companyOptions = `${apiBaseUrl}/api/v1/companies?pageSize=100`;
    const releaseCompanyOptions = Promise.withResolvers<void>();
    let creationAttempts = 0;
    try {
      if (accountUrl) {
        await page.goto(accountUrl);
        await expect(
          page.getByRole("heading", { name: "No account conversations yet" }),
        ).toBeVisible();
        await page.route(companyOptions, async (route) => {
          await releaseCompanyOptions.promise;
          await route.continue();
        });
        page.on("request", (observed) => {
          if (
            observed.url() === `${apiBaseUrl}/api/v1/interactions` &&
            observed.method() === "POST"
          ) {
            creationAttempts += 1;
          }
        });
        await page.getByRole("link", { name: "Add conversation" }).click();
      } else {
        await page.goto("/conversations/new");
      }
      const titleField = page.getByLabel("Title", { exact: true });
      await titleField.fill(title);
      await page
        .getByLabel("Conversation type")
        .selectOption(scenario.interactionType);
      if (accountUrl) {
        await expect(
          page.getByRole("button", { name: "Verifying linked company…" }),
        ).toBeDisabled();
        if (process.env.CAPTURE_FIRST_ACCOUNT_MEETING_SCREENSHOT === "1") {
          await page
            .getByRole("region", { name: "Add conversation" })
            .screenshot({
              path: "../../docs/07-sprints/assets/first-account-meeting-verification.png",
              animations: "disabled",
            });
        }
        await titleField.press("Enter");
        await expect(page).toHaveURL(/\/conversations\/new\?companyId=/);
      }
    } finally {
      releaseCompanyOptions.resolve();
    }
    if (account) {
      await expect(page.getByLabel("Company")).toHaveValue(account.id);
      await page.unroute(companyOptions);
    }
    const created = page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname === "/api/v1/interactions" &&
        response.request().method() === "POST",
    );
    await page.getByRole("button", { name: "Add conversation" }).click();
    const createdResponse = await created;
    expect(createdResponse.status()).toBe(201);
    conversation = (await createdResponse.json()) as Interaction;
    if (account) expect(creationAttempts).toBe(1);
    expect(conversation).toMatchObject({
      title,
      interactionType: scenario.interactionType,
      companyId: account?.id ?? null,
      opportunityId: null,
      contactId: null,
      scheduledStartAt: null,
    });
    expect(conversation.meetingId).toBeTruthy();
    const conversationUrl = `/conversations/${conversation.id}`;
    const apiPath = `/api/v1/interactions/${conversation.id}`;
    const workspaceUrl = `${apiBaseUrl}${apiPath}/personal-workspace`;
    const accountCard = (accountPage: Page) =>
      accountPage.getByRole("article").filter({
        has: accountPage.getByRole("link", { name: title, exact: true }),
      });

    await expect(page).toHaveURL(new RegExp(`${conversationUrl}$`));
    await page
      .getByRole("button", { name: "Notes & capture", exact: true })
      .click();
    await page.getByLabel("Private live notes").fill(originalNote);
    await page.getByRole("button", { name: "Save private notes" }).click();
    await expect(
      page.getByText("Private notes saved.", { exact: true }),
    ).toBeVisible();
    await page
      .getByRole("button", { name: scenario.start, exact: true })
      .click();
    await page
      .getByRole("button", { name: scenario.capture, exact: true })
      .click();
    if (scenario.interactionType === "online_meeting") {
      await page.getByRole("radio", { name: /Microphone only/ }).check();
    }
    await page
      .getByRole("checkbox", { name: /I confirm participants/ })
      .check();
    const opened = page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname === `${apiPath}/recordings` &&
        response.request().method() === "POST",
    );
    await page
      .getByRole("button", { name: scenario.record, exact: true })
      .click();
    const openedResponse = await opened;
    expect(openedResponse.status()).toBe(201);
    recording = (await openedResponse.json()) as RecordingSession;
    expect(recording).toMatchObject({
      interactionId: conversation.id,
      providerMode: "mock",
      externalProcessing: false,
    });
    const recordingId = recording.id;
    const recordingPath = `${apiPath}/recordings/${recordingId}`;
    const transcriptUrl = `${apiBaseUrl}${recordingPath}/transcription`;

    await expect(page.getByText(/\d+ secure chunks? uploaded/)).toBeVisible({
      timeout: 15_000,
    });
    const duringCapture = await request.get(transcriptUrl);
    expect(duringCapture.ok()).toBeTruthy();
    expect(await duringCapture.json()).toMatchObject({
      recordingId: recording.id,
      transcriptVersionId: null,
      completedAt: null,
      text: null,
    });

    const finalisePath = `${recordingPath}/finalize`;
    const waitForFinalisation = (activePage: Page) =>
      activePage.waitForResponse(
        (response) =>
          new URL(response.url()).pathname === finalisePath &&
          response.request().method() === "POST",
      );
    const stopped = page
      .waitForResponse(
        (response) =>
          new URL(response.url()).pathname === `${recordingPath}/stop` &&
          response.request().method() === "POST",
      )
      .then(async (response) => {
        expect(response.ok()).toBeTruthy();
        expect(await response.json()).toMatchObject({
          id: recordingId,
          lifecycleStatus: "uploading",
        });
      });
    let reviewPage = page;
    let finalisedResponse: Response;
    if (accountUrl) {
      await page.route(`${apiBaseUrl}${finalisePath}`, async (route) => {
        if (route.request().method() === "POST") await route.abort("failed");
        else await route.continue();
      });
      const interrupted = page.waitForEvent("requestfailed", {
        predicate: (request) =>
          new URL(request.url()).pathname === finalisePath &&
          request.method() === "POST",
      });
      await page.getByRole("button", { name: "Stop and upload" }).click();
      await Promise.all([stopped, interrupted]);

      const pendingRecording = await request.get(
        `${apiBaseUrl}${recordingPath}`,
      );
      expect(pendingRecording.ok()).toBeTruthy();
      expect(await pendingRecording.json()).toMatchObject({
        id: recording.id,
        lifecycleStatus: "uploading",
        uploadCompletedAt: null,
      });
      await page.close();
      recoveryView = await browser.newContext();
      reviewPage = await recoveryView.newPage();
      const recordingActions: string[] = [];
      reviewPage.on("request", (observed) => {
        const path = new URL(observed.url()).pathname;
        if (
          observed.method() === "POST" &&
          path.startsWith(`${apiPath}/recordings`)
        ) {
          recordingActions.push(path);
        }
      });
      await reviewPage.goto(accountUrl);
      await accountCard(reviewPage)
        .getByRole("link", { name: "Open live workspace" })
        .click();
      await expect(
        reviewPage.getByRole("heading", { name: "Recover recording" }),
      ).toBeVisible();
      await expect(
        reviewPage.getByText(/The microphone is off in this tab/),
      ).toBeVisible();
      await expect(reviewPage.getByLabel("Private live notes")).toHaveValue(
        originalNote,
      );
      const finalised = waitForFinalisation(reviewPage);
      await reviewPage
        .getByRole("button", { name: "Retry finalisation" })
        .click();
      finalisedResponse = await finalised;
      expect(recordingActions).toEqual([finalisePath]);
    } else {
      const finalised = waitForFinalisation(page);
      await page.getByRole("button", { name: "Stop and upload" }).click();
      [, finalisedResponse] = await Promise.all([stopped, finalised]);
    }
    expect(finalisedResponse.ok()).toBeTruthy();
    const uploaded = (await finalisedResponse.json()) as RecordingSession;
    expect(uploaded.id).toBe(recording.id);
    expect(uploaded.totalBytes).toBeGreaterThan(0);
    expect(uploaded.chunkCount).toBeGreaterThan(0);

    await reviewPage
      .getByRole("button", { name: scenario.end, exact: true })
      .click();
    await expect(
      reviewPage.getByRole("heading", { name: "Conversation ended" }),
    ).toBeVisible();
    const ended = await request.get(`${apiBaseUrl}${apiPath}`);
    expect(ended.ok()).toBeTruthy();
    expect(await ended.json()).toMatchObject({
      id: conversation.id,
      organisationId: conversation.organisationId,
      meetingId: conversation.meetingId,
      interactionType: scenario.interactionType,
      lifecycleStatus: "completed",
      title,
      companyId: account?.id ?? null,
      opportunityId: null,
      contactId: null,
    });
    const meeting = await request.get(
      `${apiBaseUrl}/api/v1/meetings/${conversation.meetingId}`,
    );
    expect(meeting.ok()).toBeTruthy();
    expect(await meeting.json()).toMatchObject({
      id: conversation.meetingId,
      interactionId: conversation.id,
      meetingType: scenario.meetingType,
      status: "completed",
      companyId: account?.id ?? null,
    });
    await reviewPage
      .getByRole("button", { name: "Open Review & follow-up" })
      .click();
    await expect
      .poll(
        async () => {
          const response = await request.get(transcriptUrl);
          if (!response.ok()) return `HTTP ${response.status()}`;
          return ((await response.json()) as RecordingTranscription).status;
        },
        {
          message: "the worker to finish batch transcription",
          timeout: 20_000,
        },
      )
      .toMatch(/^(completed|failed)$/);

    const transcriptResponse = await request.get(transcriptUrl);
    expect(transcriptResponse.ok()).toBeTruthy();
    const transcript =
      (await transcriptResponse.json()) as RecordingTranscription;
    const expectedTranscript =
      "Mock customer interaction transcript captured for deterministic testing.";
    expect(transcript).toMatchObject({
      recordingId: recording.id,
      meetingId: conversation.meetingId,
      status: "completed",
      source: "recorded_audio",
      text: expectedTranscript,
    });
    expect(transcript.transcriptVersionId).toBeTruthy();

    await expect
      .poll(
        async () => {
          const response = await request.get(workspaceUrl);
          if (!response.ok()) return `HTTP ${response.status()}`;
          return ((await response.json()) as ConversationWorkspaceResponse)
            .generationState;
        },
        { message: "the worker to prepare the private draft", timeout: 30_000 },
      )
      .toBe("ready");

    await reviewPage.getByRole("button", { name: "Check status" }).click();
    await expect(
      reviewPage.getByText(
        /Your private draft for transcript version .* is ready/,
      ),
    ).toBeVisible();
    await expect(
      reviewPage.getByLabel("Your rough notes (original)"),
    ).toHaveValue(originalNote);
    const enhancedNotes = reviewPage.getByLabel("Enhanced conversation notes");
    expect(await enhancedNotes.inputValue()).toContain(originalNote);
    const followUp = reviewPage.getByLabel("Private follow-up draft");
    const followUpText = await followUp.inputValue();
    expect(followUpText).toContain("Mock customer interaction transcript");
    expect(followUpText).not.toContain(originalNote.split("\n")[0]);
    await expect(
      reviewPage.getByText("Review status: Needs review"),
    ).toBeVisible();
    await reviewPage.getByRole("button", { name: "Mark reviewed" }).click();
    await expect(reviewPage.getByText("Review status: Reviewed")).toBeVisible();

    const reviewedResponse = await request.get(workspaceUrl);
    expect(reviewedResponse.ok()).toBeTruthy();
    expect(await reviewedResponse.json()).toMatchObject({
      liveNotes: originalNote,
      followUpReviewed: true,
      generationState: "ready",
      generationTranscriptVersion: transcript.version,
      generationPersonalNotesState: "current",
    });

    independentView = await browser.newContext();
    const reopened = await independentView.newPage();
    if (accountUrl) {
      await reopened.goto(accountUrl);
      await accountCard(reopened)
        .getByRole("link", { name: "Open notes and follow-up" })
        .click();
      await expect(
        reopened.getByRole("link", { name: "Back to conversations" }),
      ).toHaveAttribute("href", accountUrl);
    } else {
      await reopened.goto(`${conversationUrl}?view=review`);
    }
    await expect(reopened.getByText("Review status: Reviewed")).toBeVisible();
    await expect(
      reopened.getByLabel("Your rough notes (original)"),
    ).toHaveValue(originalNote);
    await expect(reopened.getByLabel("Private follow-up draft")).toHaveValue(
      followUpText,
    );
    const recordingReview = reopened.getByRole("region", {
      name: "Recording and transcript",
    });
    await expect(
      recordingReview.getByText(expectedTranscript, { exact: true }),
    ).toBeVisible();
    await expect(
      recordingReview.getByRole("button", {
        name: /start recording|start microphone capture/i,
      }),
    ).toHaveCount(0);
    if (accountUrl) {
      const recordingUrl = `${apiBaseUrl}${recordingPath}`;
      const storedConsent = await reopened.request.get(recordingUrl);
      expect(storedConsent.ok()).toBeTruthy();
      expect(await storedConsent.json()).toMatchObject({
        id: recording.id,
        lifecycleStatus: "completed",
        consentState: "acknowledged",
      });

      const localFollowUp = "Unsaved private wording in the first review tab.";
      await expect(
        reviewPage
          .getByRole("region", { name: "Recording and transcript" })
          .getByText(expectedTranscript, { exact: true }),
      ).toBeVisible();
      await followUp.fill(localFollowUp);
      await reviewPage
        .getByRole("button", { name: "Relationship history" })
        .click();
      const priorReadFetched = Promise.withResolvers<void>();
      const releasePriorRead = Promise.withResolvers<void>();
      const priorReadReleased = Promise.withResolvers<void>();
      await reopened.route(
        transcriptUrl,
        async (route) => {
          const beforeDeletion = await route.fetch();
          expect(beforeDeletion.ok()).toBeTruthy();
          priorReadFetched.resolve();
          await releasePriorRead.promise;
          await route.fulfill({ response: beforeDeletion });
          priorReadReleased.resolve();
        },
        { times: 1 },
      );
      try {
        await reopened.evaluate(() => window.dispatchEvent(new Event("focus")));
        await priorReadFetched.promise;
        await expect(
          recordingReview.getByText("Loading the recording and transcript…"),
        ).toBeVisible();
        await expect(recordingReview.getByText(expectedTranscript)).toHaveCount(
          0,
        );

        const deleted = await reviewPage.request.delete(recordingUrl);
        expect(deleted.ok()).toBeTruthy();
        expect(await deleted.json()).toMatchObject({
          id: recording.id,
          deleted: true,
        });
        const deletedTranscript = await reopened.request.get(transcriptUrl);
        expect(deletedTranscript.status()).toBe(404);

        await reopened.evaluate(() => window.dispatchEvent(new Event("focus")));
        await expect(
          recordingReview.getByText(
            "There is no recording available to review.",
          ),
        ).toBeVisible();
      } finally {
        releasePriorRead.resolve();
      }
      await priorReadReleased.promise;
      await expect(recordingReview.getByText(expectedTranscript)).toHaveCount(
        0,
      );
      await expect(reopened.getByLabel("Private follow-up draft")).toHaveValue(
        followUpText,
      );
      await expect(reopened.getByText("Review status: Reviewed")).toBeVisible();

      await reviewPage
        .getByRole("button", { name: "Review & follow-up", exact: true })
        .click();
      await expect(
        reviewPage.getByText("There is no recording available to review."),
      ).toBeVisible();
      await expect(
        reviewPage.getByLabel("Private follow-up draft"),
      ).toHaveValue(localFollowUp);
      const savedAfterDeletion = await reopened.request.get(workspaceUrl);
      expect(savedAfterDeletion.ok()).toBeTruthy();
      expect(await savedAfterDeletion.json()).toMatchObject({
        followUpDraft: followUpText,
        followUpReviewed: true,
      });
    }
    if (scenario.interactionType === "online_meeting") {
      await expect(
        reopened.getByText(
          /Companion records meeting audio only when you start capture/,
        ),
      ).toBeVisible();
      if (process.env.CAPTURE_ONLINE_RECORDING_REVIEW_SCREENSHOT === "1") {
        await reopened.screenshot({
          path: "../../docs/07-sprints/assets/online-recording-transcript-review.png",
          animations: "disabled",
        });
      }
    } else if (
      process.env.CAPTURE_IN_PERSON_RECORDING_REVIEW_SCREENSHOT === "1"
    ) {
      await reopened.screenshot({
        path: "../../docs/07-sprints/assets/in-person-recording-transcript-review.png",
        animations: "disabled",
      });
    }
  } finally {
    if (!page.isClosed()) await page.close();
    if (recoveryView) await recoveryView.close();
    if (independentView) await independentView.close();
    if (recording) {
      const deleted = await request.delete(
        `${apiBaseUrl}/api/v1/interactions/${recording.interactionId}/recordings/${recording.id}`,
      );
      expect(deleted.ok()).toBeTruthy();
      expect(await deleted.json()).toMatchObject({
        id: recording.id,
        deleted: true,
      });
    }
    if (conversation?.meetingId) {
      if (account) {
        const unlinked = await request.patch(
          `${apiBaseUrl}/api/v1/meetings/${conversation.meetingId}`,
          { data: { companyId: null } },
        );
        expect(unlinked.ok()).toBeTruthy();
      }
      await scrubWorkspaceAndDeleteMeeting(request, {
        id: conversation.meetingId,
        interactionId: conversation.id,
      });
    }
    if (account) {
      const removed = await request.delete(
        `${apiBaseUrl}/api/v1/companies/${account.id}`,
      );
      expect(removed.status()).toBe(204);
    }
  }
}
