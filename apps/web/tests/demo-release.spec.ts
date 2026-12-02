import { test, expect } from "@playwright/test";

for (const width of [1440, 390]) {
  test(`demo release remains interactive and never calls business APIs at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 1000 });
    const requests: string[] = [], errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.route("**/api/**", route => {
      requests.push(route.request().url());
      return route.abort();
    });
    await page.goto("/?mode=live");
    const toolbar = page.getByRole("region", { name: "图谱工具栏", exact: true });
    await expect(toolbar).toBeVisible();
    await expect(toolbar).toContainText("12 个项目 · 快照");
    await expect(page.locator(".repo-index-row")).toHaveCount(12);
    await expect(page.getByRole("textbox", { name: "启发词" })).toBeDisabled();
    await expect(page.getByRole("button", { name: "搜索", exact: true })).toBeDisabled();
    await expect(page.getByRole("button", { name: "随便看看", exact: true })).toBeDisabled();
    await expect(page.getByText("历史快照 · 对话未启用", { exact: true })).toBeVisible();
    await expect(page.locator(".graph-scene canvas")).toBeVisible();
    await page.locator(".repo-index-row > button").first().click();
    const detail = page.getByRole("dialog", { name: "项目详情 mudler/LocalAI", exact: true });
    await expect(detail.getByRole("heading", { name: "mudler/LocalAI", exact: true })).toBeVisible();
    await expect(detail.locator(".knowledge-fact").first()).toBeVisible();
    await detail.getByRole("button", { name: "关闭详情", exact: true }).click();
    await page.getByRole("tab", { name: "路线", exact: true }).click();
    await expect(page.locator(".atlas-status").getByRole("status")).toContainText("61 条事实");
    await expect(page.getByRole("tablist", { name: "探索路线", exact: true }).getByRole("tab")).toHaveCount(7);
    await expect(page.getByRole("button", { name: "重新核对项目材料", exact: true })).toBeDisabled();
    await page.getByRole("tab", { name: "项目", exact: true }).click();
    await toolbar.getByRole("button", { name: "多选", exact: true }).click();
    for (let i = 0; i < 2; i++) await page.locator(".repo-index").getByRole("checkbox").nth(i).check();
    await expect(page.locator(".selection-item")).toHaveCount(2);
    await page.getByRole("button", { name: "查看选集", exact: true }).click();
    const pending = page.waitForEvent("download");
    await page.getByRole("button", { name: "导出选集", exact: true }).click();
    expect((await pending).suggestedFilename()).toBe("poros-selection.json");
    await page.getByRole("button", { name: "关闭选集", exact: true }).click();
    await page.waitForTimeout(2500);
    const canvas = await page.locator(".graph-scene canvas").screenshot();
    const colored = await page.evaluate(async encoded => {
      const image = new Image();
      image.src = `data:image/png;base64,${encoded}`;
      await image.decode();
      const output = document.createElement("canvas");
      output.width = image.width; output.height = image.height;
      const ctx = output.getContext("2d")!;
      ctx.drawImage(image, 0, 0);
      const pixels = ctx.getImageData(0, 0, output.width, output.height).data;
      let count = 0;
      for (let i = 0; i < pixels.length; i += 4)
        if (Math.max(pixels[i], pixels[i + 1], pixels[i + 2]) - Math.min(pixels[i], pixels[i + 1], pixels[i + 2]) > 30) count++;
      return count;
    }, canvas.toString("base64"));
    expect(colored).toBeGreaterThan(50);
    await page.screenshot({ path: `test-results/demo-${width}.png`, fullPage: true });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(requests).toEqual([]);
    expect(errors).toEqual([]);
  });
}
