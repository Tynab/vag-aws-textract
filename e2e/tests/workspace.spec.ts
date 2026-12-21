import { expect, Page, test } from "@playwright/test";
import { randomBytes } from "node:crypto";
import path from "node:path";

const fixture = (name: string) => path.join(__dirname, "..", "fixtures", name);
const password = randomBytes(12).toString("base64url");

async function register(page: Page, email: string) {
  await page.goto("/");
  await page
    .getByRole("button", { name: "Chưa có tài khoản? Đăng ký" })
    .click();
  await page.getByLabel("Họ và tên").fill("Luật sư Kiểm Thử");
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Mật khẩu").fill(password);
  await page.getByRole("button", { name: "Tạo tài khoản" }).click();
  await expect(
    page.getByRole("heading", { name: "Kho tài liệu pháp lý" }),
  ).toBeVisible();
}

async function upload(page: Page, file: string, title: string) {
  await page.getByLabel("Tiêu đề tài liệu").fill(title);
  await page.locator('input[type="file"]').setInputFiles(fixture(file));
  await page.getByRole("button", { name: "Tải lên và xử lý" }).click();
}

// Next.js adds an empty role="alert" route announcer, so match on the text as well.
const alert = (page: Page, text: string) =>
  page.getByRole("alert").filter({ hasText: text });

const row = (page: Page, title: string) =>
  page.locator(".document-list article").filter({ hasText: title });

// The page runs under a nonce-based CSP: anything it blocks is a bug.
test.beforeEach(async ({ context }) => {
  await context.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", (event) => {
      const page = window as { cspBlocked?: string[] };
      (page.cspBlocked ??= []).push(
        `${event.violatedDirective} ${event.blockedURI}`,
      );
    });
  });
});

test.afterEach(async ({ page }) => {
  const blocked = await page.evaluate(
    () => (window as { cspBlocked?: string[] }).cspBlocked,
  );
  expect(blocked ?? []).toEqual([]);
});

test("upload, ask with page images, reprocess, delete and sign out", async ({
  page,
  context,
}) => {
  const email = `e2e-${Date.now()}@example.vn`;
  await register(page, email);

  // The session token never reaches JavaScript.
  expect(await page.evaluate(() => document.cookie)).not.toContain(
    "legalsight_session",
  );
  const cookies = await context.cookies();
  expect(
    cookies.find((cookie) => cookie.name === "legalsight_session")?.httpOnly,
  ).toBe(true);

  // An unsupported file is refused with a readable message.
  await upload(page, "notes.txt", "Ghi chú");
  await expect(alert(page, "Chỉ hỗ trợ PDF, PNG, JPEG và TIFF")).toBeVisible();

  await upload(page, "nghi-dinh.pdf", "Nghị định 130");
  await expect(page.getByRole("status")).toContainText(
    "Đã gửi tài liệu sang Textract",
  );
  await expect(row(page, "Nghị định 130")).toContainText("Sẵn sàng", {
    timeout: 45_000,
  });
  await expect(row(page, "Nghị định 130")).toContainText("2 trang");

  await upload(page, "scan.png", "Ảnh scan biên bản");
  await expect(row(page, "Ảnh scan biên bản")).toContainText("Sẵn sàng", {
    timeout: 45_000,
  });

  // Ask only within the PDF.
  await page.getByLabel("Chọn Nghị định 130").check();
  await expect(
    page.getByText("Chỉ hỏi trong 1 tài liệu đã chọn"),
  ).toBeVisible();
  await page.getByLabel("Câu hỏi").fill("Nghị định này điều chỉnh vấn đề gì?");
  await page.getByRole("button", { name: "Phân tích" }).click();
  const answer = page.locator(".answer");
  await expect(answer).toContainText("Theo [Nghị định 130, trang");
  await expect(answer.getByRole("button", { name: /Ảnh scan/ })).toHaveCount(0);

  // A citation opens the page image it points to.
  await answer.getByRole("button", { name: /Nghị định 130 · trang 1/ }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  const image = dialog.getByRole("img", { name: /Ảnh trang 1/ });
  await expect(image).toBeVisible();
  expect(
    await image.evaluate((element: HTMLImageElement) => element.naturalWidth),
  ).toBeGreaterThan(0);
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();

  // The original file opens in a new tab (headless Chromium downloads PDFs, so watch the request).
  const opened = context.waitForEvent("request", (request) =>
    request.url().includes("/api/v1/_e2e/s3/"),
  );
  await row(page, "Nghị định 130")
    .getByRole("button", { name: /Mở tệp gốc/ })
    .click();
  expect((await (await opened).response())?.status()).toBe(200);

  // Reprocessing runs the pipeline again and ends ready.
  page.once("dialog", (prompt) => prompt.accept());
  await row(page, "Nghị định 130")
    .getByRole("button", { name: /Xử lý lại/ })
    .click();
  await expect(row(page, "Nghị định 130")).toContainText("Sẵn sàng", {
    timeout: 45_000,
  });

  // Deleting removes the document.
  page.once("dialog", (prompt) => prompt.accept());
  await row(page, "Ảnh scan biên bản")
    .getByRole("button", { name: /Xoá/ })
    .click();
  await expect(row(page, "Ảnh scan biên bản")).toHaveCount(0);

  // Signing out revokes the session on the server, not only in this browser.
  const token = (await context.cookies()).find(
    (c) => c.name === "legalsight_session",
  )!.value;
  await page
    .getByRole("button", { name: "Đăng xuất trên mọi thiết bị" })
    .click();
  await expect(
    page.getByRole("heading", { name: "Chào mừng trở lại" }),
  ).toBeVisible();
  await expect(page.getByRole("status")).toContainText(
    "Đã đăng xuất trên mọi thiết bị",
  );
  await context.addCookies([
    {
      name: "legalsight_session",
      value: token,
      url: page.url(),
      httpOnly: true,
    },
  ]);
  expect((await page.request.get("/api/v1/auth/me")).status()).toBe(401);

  // Signing in again shows the remaining document; a reload keeps the session.
  await page.getByLabel("Email").fill(email.toUpperCase());
  await page.getByLabel("Mật khẩu").fill(password);
  await page.getByRole("button", { name: "Đăng nhập" }).click();
  await expect(row(page, "Nghị định 130")).toBeVisible();
  await page.reload();
  await expect(row(page, "Nghị định 130")).toBeVisible();
});

test("wrong password shows an error and documents stay private", async ({
  page,
  browser,
}) => {
  const email = `owner-${Date.now()}@example.vn`;
  await register(page, email);
  await upload(page, "nghi-dinh.pdf", "Hồ sơ riêng");
  await expect(row(page, "Hồ sơ riêng")).toBeVisible();

  const other = await browser.newContext();
  const stranger = await other.newPage();
  await register(stranger, `stranger-${Date.now()}@example.vn`);
  await expect(stranger.getByText("Chưa có tài liệu nào")).toBeVisible();
  await stranger.getByRole("button", { name: "Đăng xuất" }).click();
  await stranger.getByLabel("Email").fill(email);
  await stranger.getByLabel("Mật khẩu").fill(`${password}-wrong`);
  await stranger.getByRole("button", { name: "Đăng nhập" }).click();
  await expect(alert(stranger, "Email hoặc mật khẩu không đúng")).toBeVisible();
  await other.close();
});
