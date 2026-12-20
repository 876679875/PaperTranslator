/* global Zotero, Services */

const PLUGIN_ID = "paper-bilingual-translator@local.tool";
const MENU_SEP_ID = "pbt-itemmenu-separator";
const MENU_TRANSLATE_ID = "pbt-itemmenu-translate";
const MENU_PING_ID = "pbt-itemmenu-ping";
const PREF_PORT = "extensions.paper-bilingual-translator.port";
const DEFAULT_PORT = 18890;

const injectedWindows = new Set();

function getBridgeBaseUrl() {
  let port = DEFAULT_PORT;
  try {
    const saved = Zotero.Prefs.get(PREF_PORT, true);
    if (saved && Number(saved) > 0) {
      port = Number(saved);
    }
  } catch (_) {
    // 忽略读取失败，使用默认端口
  }
  return `http://127.0.0.1:${port}`;
}

function isTranslatedPdfName(name) {
  const lower = String(name || "").toLowerCase();
  return (
    lower.endsWith(".dual.pdf") ||
    lower.endsWith(".mono.pdf") ||
    lower.endsWith("-dual.pdf") ||
    lower.endsWith("-mono.pdf") ||
    lower.includes("[双语]") ||
    lower.includes("[中文]")
  );
}

async function httpJson(method, url, payload) {
  const options = {
    headers: { "Content-Type": "application/json" },
    responseType: "json",
    timeout: 15000,
  };
  if (payload !== undefined) {
    options.body = JSON.stringify(payload);
  }
  const xhr = await Zotero.HTTP.request(method, url, options);
  if (xhr.response && typeof xhr.response === "object") {
    return xhr.response;
  }
  try {
    return JSON.parse(xhr.responseText || "{}");
  } catch (_) {
    return {};
  }
}

function showNotice(headline, message, closeMs = 4500) {
  const pw = new Zotero.ProgressWindow({ closeOnClick: true });
  pw.changeHeadline(headline);
  pw.addDescription(message);
  pw.show();
  if (closeMs > 0) {
    pw.startCloseTimer(closeMs);
  }
  return pw;
}

async function collectSelectedPdfTargets(win) {
  const pane = win.ZoteroPane;
  if (!pane) return [];
  const selected = pane.getSelectedItems() || [];
  const targets = [];
  const seenAttachmentIds = new Set();

  for (const item of selected) {
    if (item.isAttachment()) {
      if (
        item.attachmentContentType === "application/pdf" &&
        !seenAttachmentIds.has(item.id)
      ) {
        const parentItem = item.parentItemID
          ? await Zotero.Items.getAsync(item.parentItemID)
          : null;
        seenAttachmentIds.add(item.id);
        targets.push({ attachment: item, parentItem });
      }
      continue;
    }

    if (item.isRegularItem()) {
      const attachmentIds = item.getAttachments();
      for (const attId of attachmentIds) {
        if (seenAttachmentIds.has(attId)) continue;
        const att = await Zotero.Items.getAsync(attId);
        if (!att || att.attachmentContentType !== "application/pdf") continue;
        const filename = att.attachmentFilename || att.getField("title") || "";
        if (isTranslatedPdfName(filename)) continue;
        seenAttachmentIds.add(att.id);
        targets.push({ attachment: att, parentItem: item });
        break; // 每篇文献默认取首个原版 PDF
      }
    }
  }
  return targets;
}

async function pollJobUntilDone(baseUrl, jobId, onProgress) {
  const maxPolls = 900; // 最多等待 30 分钟
  for (let i = 0; i < maxPolls; i++) {
    await Zotero.Promise.delay(2000);
    const data = await httpJson("GET", `${baseUrl}/api/jobs/${jobId}`);
    if (onProgress && data.message) {
      onProgress(data.status, data.message);
    }
    if (data.status === "done" || data.status === "failed" || data.status === "cancelled") {
      return data;
    }
  }
  return { status: "failed", error: "等待翻译超时（超过 30 分钟）" };
}

async function handlePingCommand() {
  const baseUrl = getBridgeBaseUrl();
  try {
    const info = await httpJson("GET", `${baseUrl}/api/health`);
    if (info && info.ok) {
      showNotice(
        "双语翻译工具连接正常",
        `已连接本地服务 (${baseUrl})，当前队列：${info.queue_size != null ? info.queue_size : 0} 篇。`
      );
      return;
    }
    showNotice("连接异常", `收到非预期响应：${baseUrl}`, 6000);
  } catch (err) {
    showNotice(
      "未连接到双语翻译工具",
      `请先双击启动桌面翻译工具，再重试。\n目标地址：${baseUrl}`,
      6000
    );
  }
}

async function handleTranslateCommand(win) {
  const baseUrl = getBridgeBaseUrl();
  const targets = await collectSelectedPdfTargets(win);
  if (!targets.length) {
    showNotice("未找到可翻译 PDF", "请选中包含 PDF 附件的文献条目，或直接选中 PDF 附件。");
    return;
  }

  try {
    const health = await httpJson("GET", `${baseUrl}/api/health`);
    if (!health || !health.ok) {
      throw new Error("服务响应异常");
    }
  } catch (_) {
    showNotice(
      "请先启动双语翻译工具",
      `无法连接本地服务 (${baseUrl})。\n请先运行“启动翻译工具.bat”，保持窗口开启后再试。`,
      7000
    );
    return;
  }

  const pw = new Zotero.ProgressWindow({ closeOnClick: false });
  pw.changeHeadline("双语论文翻译");
  pw.show();

  let successCount = 0;
  let failCount = 0;

  for (const { attachment, parentItem } of targets) {
    const title =
      (parentItem && parentItem.getField("title")) ||
      attachment.getField("title") ||
      attachment.attachmentFilename ||
      "未命名论文";
    const line = new pw.ItemProgress(
      "chrome://zotero/skin/treeitem-attachment-pdf.png",
      `提交中：${title}`
    );

    try {
      const pdfPath = await attachment.getFilePathAsync();
      if (!pdfPath) {
        line.setError();
        line.setText(`跳过（本地无 PDF 文件）：${title}`);
        failCount++;
        continue;
      }

      const created = await httpJson("POST", `${baseUrl}/api/jobs`, {
        pdf_path: pdfPath,
        title,
        source: "zotero",
        zotero_parent_id: parentItem ? parentItem.id : null,
        zotero_attachment_id: attachment.id,
      });

      if (!created || !created.job_id) {
        throw new Error((created && created.error) || "提交任务失败");
      }

      line.setProgress(15);
      line.setText(`翻译中：${title}`);

      const result = await pollJobUntilDone(baseUrl, created.job_id, (status, msg) => {
        if (status === "running") {
          line.setProgress(55);
          line.setText(`翻译中：${title} (${msg})`);
        }
      });

      if (result.status !== "done") {
        throw new Error(result.error || result.message || "翻译未完成");
      }

      const filesToAttach = [];
      if (result.dual_pdf) {
        filesToAttach.push({ path: result.dual_pdf, prefix: "[双语]" });
      }
      if (result.mono_pdf && !result.dual_pdf) {
        filesToAttach.push({ path: result.mono_pdf, prefix: "[中文]" });
      } else if (result.mono_pdf && result.attach_mono) {
        filesToAttach.push({ path: result.mono_pdf, prefix: "[中文]" });
      }

      if (!filesToAttach.length) {
        throw new Error("翻译完成但未返回可挂载的 PDF 路径");
      }

      const libraryID = parentItem ? parentItem.libraryID : attachment.libraryID;
      const parentItemID = parentItem ? parentItem.id : undefined;

      for (const f of filesToAttach) {
        await Zotero.Attachments.importFromFile({
          file: f.path,
          libraryID,
          parentItemID,
          title: `${f.prefix} ${title}`,
        });
      }

      line.setProgress(100);
      line.setText(`已完成并挂回附件：${title}`);
      successCount++;
    } catch (err) {
      Zotero.logError(err);
      line.setError();
      line.setText(`失败：${title} (${err.message || err})`);
      failCount++;
    }
  }

  pw.addDescription(`全部处理结束：成功 ${successCount} 篇，失败 ${failCount} 篇。`);
  pw.startCloseTimer(8000);
}

function addMenuToWindow(win) {
  const doc = win.document;
  if (!doc) return;
  const itemMenu = doc.getElementById("zotero-itemmenu");
  if (!itemMenu || doc.getElementById(MENU_TRANSLATE_ID)) return;

  const sep = doc.createXULElement
    ? doc.createXULElement("menuseparator")
    : doc.createElement("menuseparator");
  sep.id = MENU_SEP_ID;

  const translateItem = doc.createXULElement
    ? doc.createXULElement("menuitem")
    : doc.createElement("menuitem");
  translateItem.id = MENU_TRANSLATE_ID;
  translateItem.setAttribute("label", "双语翻译 PDF（发送到桌面工具）");
  translateItem.addEventListener("command", () => {
    handleTranslateCommand(win);
  });

  const pingItem = doc.createXULElement
    ? doc.createXULElement("menuitem")
    : doc.createElement("menuitem");
  pingItem.id = MENU_PING_ID;
  pingItem.setAttribute("label", "检查双语翻译工具连接");
  pingItem.addEventListener("command", () => {
    handlePingCommand();
  });

  itemMenu.appendChild(sep);
  itemMenu.appendChild(translateItem);
  itemMenu.appendChild(pingItem);
  injectedWindows.add(win);
}

function removeMenuFromWindow(win) {
  const doc = win && win.document;
  if (!doc) return;
  for (const id of [MENU_SEP_ID, MENU_TRANSLATE_ID, MENU_PING_ID]) {
    const el = doc.getElementById(id);
    if (el) el.remove();
  }
  injectedWindows.delete(win);
}

function install() {}

function uninstall() {}

function startup() {
  for (const win of Zotero.getMainWindows()) {
    addMenuToWindow(win);
  }
}

function shutdown() {
  for (const win of Array.from(injectedWindows)) {
    removeMenuFromWindow(win);
  }
}

function onMainWindowLoad({ window }) {
  addMenuToWindow(window);
}

function onMainWindowUnload({ window }) {
  removeMenuFromWindow(window);
}
