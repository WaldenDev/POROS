import { test, expect } from "@playwright/test";

const api = "http://127.0.0.1:8879";

for (const width of [1440, 390]) {
  test(`real API: save, reload, rename and missing-model error (${width}px)`, async ({ page, request }) => {
    await page.setViewportSize({ width, height: 1000 });
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    expect((await request.get(`${api}/api/health`)).ok()).toBeTruthy();
    expect((await request.get(`${api}/api/sessions`)).status()).toBe(404);
    await page.goto("/");
    const draft = page.getByRole("textbox", { name: "探索需求", exact: true });
    await expect(draft).toBeEnabled();
    const previous = await page.evaluate(() => localStorage.getItem("poros-active-session"));
    await page.getByRole("button", { name: "新建会话", exact: true }).click();
    await expect.poll(() => page.evaluate(() => localStorage.getItem("poros-active-session"))).not.toBe(previous);
    await expect(draft).toBeEnabled();
    const text = `Find coding agents with persistent memory (${width})`;
    await draft.fill(text);
    await expect.poll(async () => {
      const id = await page.evaluate(() => localStorage.getItem("poros-active-session"));
      if (!id) return null;
      const value = await (await request.get(`${api}/api/explore/sessions/${id}`)).json();
      return value.view.ui.draft;
    }).toBe(text);
    await page.reload();
    await expect(draft).toHaveValue(text);
    await page.getByRole("button", { name: "重命名会话", exact: true }).click();
    await page.getByRole("textbox", { name: "会话名称", exact: true }).fill(`Smoke ${width}`);
    await page.getByRole("button", { name: "保存名称", exact: true }).click();
    await expect(page.getByRole("dialog")).not.toBeVisible();
    await expect(page.getByRole("navigation", { name: "会话管理" })).toContainText(`Smoke ${width}`);
    await page.getByRole("button", { name: "发送需求", exact: true }).click();
    await expect(page.getByRole("alert")).toContainText(/模型|配置/);
    await expect(draft).toBeEnabled();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(errors).toEqual([]);
    await page.screenshot({ path: `test-results/start-${width}.png`, fullPage: true });
  });
}
