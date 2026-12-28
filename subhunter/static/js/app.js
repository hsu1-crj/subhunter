/* subhunter V5.1 全站原生交互脚本（零构建、纯模态框/Toast、高性能无磁吸监听） */

(() => {
    const getCsrf = () => document.querySelector('meta[name="subhunter-csrf"]')?.content || "";
    const jsonHeaders = () => ({
        "Content-Type": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "X-Subhunter-CSRF": getCsrf(),
    });
    const xhrHeaders = () => ({
        "X-Requested-With": "XMLHttpRequest",
        "X-Subhunter-CSRF": getCsrf(),
    });

    // ===== 1. 主题切换（默认浅色纸感，支持切换深色）=====
    window.toggleTheme = function toggleTheme() {
        const root = document.documentElement;
        const next = (root.getAttribute("data-theme") || "light") === "dark" ? "light" : "dark";
        root.setAttribute("data-theme", next);
        localStorage.setItem("subhunter-theme", next);
    };
    const savedTheme = localStorage.getItem("subhunter-theme");
    if (savedTheme) document.documentElement.setAttribute("data-theme", savedTheme);

    // ===== 2. Toast 通知系统（全面替代浏览器弹窗）=====
    window.showToast = function showToast(message, variant = "info", durationMs = 3600) {
        let stack = document.getElementById("toast-stack");
        if (!stack) {
            stack = document.createElement("div");
            stack.id = "toast-stack";
            stack.className = "toast-stack";
            stack.setAttribute("aria-live", "polite");
            document.body.appendChild(stack);
        }
        const el = document.createElement("div");
        el.className = `toast ${variant}`;
        el.textContent = message;
        stack.appendChild(el);
        setTimeout(() => el.remove(), durationMs);
    };

    function errorMessage(text, status) {
        try {
            const data = JSON.parse(text);
            if (data && data.error) return data.error;
        } catch (_) { /* ignore */ }
        return `请求失败 (${status})`;
    }

    // ===== 3. 局部刷新首页消费看板与顶栏胶囊（无整页闪白）=====
    window.refreshSpendingDashboard = async function refreshSpendingDashboard(targetMonth) {
        const monthSel = document.getElementById("spending-month-selector");
        const month = targetMonth || monthSel?.value || new URLSearchParams(location.search).get("month") || "";
        const isDashboard = !!document.getElementById("spending-card");
        const isTransactions = !!document.getElementById("transactions-table-wrap");
        const url = isDashboard
            ? (month ? `/?month=${encodeURIComponent(month)}` : "/")
            : isTransactions
                ? location.pathname + location.search
                : "/";
        try {
            const resp = await fetch(url, { headers: { "X-Requested-With": "XMLHttpRequest" } });
            if (!resp.ok) return;
            const doc = new DOMParser().parseFromString(await resp.text(), "text/html");
            const ids = [
                "header-spending-pill",
                "trend-card",
                "spending-card",
                "budgets-goals-card",
                "anomalies-card",
                "transactions-summary-bar",
                "transactions-table-wrap",
                "overrides-panel",
            ];
            const curOnboarding = document.getElementById("onboarding-card");
            const updOnboarding = doc.getElementById("onboarding-card");
            if (curOnboarding && !updOnboarding) curOnboarding.remove();
            else if (curOnboarding && updOnboarding) curOnboarding.replaceWith(updOnboarding);
            for (const id of ids) {
                const cur = document.getElementById(id);
                const upd = doc.getElementById(id);
                if (cur && upd) cur.replaceWith(upd);
            }
            bindDashboardInteractions();
            bindTransactionsInteractions();
        } catch (_) { /* 静默容错 */ }
    };

    window.addEventListener("subhunter:data-changed", () => {
        window.refreshSpendingDashboard();
    });

    // ===== 4. 统一导入模态框（含 zip 密码输入与眼睛开关）=====
    const importModal = document.getElementById("import-modal");
    const importFileInput = document.getElementById("import-file-input");
    const importFileList = document.getElementById("import-file-list");
    const importPasswordWrap = document.getElementById("import-password-wrap");
    const importPasswordInput = document.getElementById("import-password-input");
    const importPasswordToggle = document.getElementById("import-password-toggle");
    const importSubmitBtn = document.getElementById("import-submit-btn");
    const importProgressBox = document.getElementById("import-progress-box");
    const importProgressBar = document.getElementById("import-progress-bar");
    const importProgressText = document.getElementById("import-progress-text");
    const importSummarySlot = document.getElementById("import-summary-slot");
    let queuedFiles = [];

    function renderQueuedFiles() {
        if (!importFileList) return;
        importFileList.replaceChildren();
        let hasZip = false;
        for (const file of queuedFiles) {
            if (file.name.toLowerCase().endsWith(".zip")) hasZip = true;
            const li = document.createElement("li");
            const nameSpan = document.createElement("span");
            nameSpan.textContent = file.name;
            const sizeSpan = document.createElement("span");
            sizeSpan.className = "text-muted";
            sizeSpan.textContent = `${Math.max(1, Math.round(file.size / 1024))} KB`;
            li.append(nameSpan, sizeSpan);
            importFileList.appendChild(li);
        }
        if (importPasswordWrap) importPasswordWrap.hidden = !hasZip;
        if (importSubmitBtn) importSubmitBtn.disabled = queuedFiles.length === 0;
    }

    window.openImportModal = function openImportModal(files) {
        if (!importModal) return;
        if (files && files.length) {
            queuedFiles = Array.from(files);
        }
        if (importSummarySlot) importSummarySlot.replaceChildren();
        if (importProgressBox) importProgressBox.hidden = true;
        renderQueuedFiles();
        importModal.hidden = false;
    };

    window.closeImportModal = function closeImportModal() {
        if (!importModal) return;
        importModal.hidden = true;
        queuedFiles = [];
        if (importFileInput) importFileInput.value = "";
        if (importPasswordInput) importPasswordInput.value = "";
        renderQueuedFiles();
    };

    if (importPasswordToggle && importPasswordInput) {
        importPasswordToggle.addEventListener("click", () => {
            const isPwd = importPasswordInput.type === "password";
            importPasswordInput.type = isPwd ? "text" : "password";
            importPasswordToggle.textContent = isPwd ? "隐藏" : "显示";
        });
    }

    if (importFileInput) {
        importFileInput.addEventListener("change", () => {
            queuedFiles = Array.from(importFileInput.files || []);
            renderQueuedFiles();
        });
    }

    const importDropArea = document.getElementById("import-drop-area");
    if (importDropArea && importFileInput) {
        importDropArea.addEventListener("click", () => importFileInput.click());
        importDropArea.addEventListener("dragover", e => { e.preventDefault(); importDropArea.classList.add("is-dragover"); });
        importDropArea.addEventListener("dragleave", () => importDropArea.classList.remove("is-dragover"));
        importDropArea.addEventListener("drop", e => {
            e.preventDefault();
            importDropArea.classList.remove("is-dragover");
            if (e.dataTransfer?.files?.length) {
                queuedFiles = Array.from(e.dataTransfer.files);
                renderQueuedFiles();
            }
        });
    }

    async function runNormalizeStream() {
        if (importProgressBox) importProgressBox.hidden = false;
        if (importProgressBar) importProgressBar.value = 15;
        if (importProgressText) importProgressText.textContent = "正在按消费分类标准执行商户归一…";
        const resp = await fetch("/api/normalize/stream", {
            method: "POST",
            headers: xhrHeaders(),
        });
        if (!resp.ok || !resp.body) {
            throw new Error(errorMessage(await resp.text(), resp.status));
        }
        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        let normStats = null;
        for (;;) {
            const { value, done } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            let idx;
            while ((idx = buffer.indexOf("\n\n")) >= 0) {
                const frame = buffer.slice(0, idx);
                buffer = buffer.slice(idx + 2);
                let ev = "message";
                const lines = [];
                for (const line of frame.split("\n")) {
                    if (line.startsWith("event:")) ev = line.slice(6).trim();
                    else if (line.startsWith("data:")) lines.push(line.slice(5).trim());
                }
                if (!lines.length) continue;
                const payload = JSON.parse(lines.join("\n"));
                if (ev === "progress" && importProgressText) {
                    importProgressText.textContent = payload;
                } else if (ev === "item" && importProgressBar && importProgressText) {
                    const pct = payload.total ? Math.floor((payload.completed / payload.total) * 100) : 100;
                    importProgressBar.value = Math.max(15, Math.min(99, pct));
                    importProgressText.textContent = `消费归类进度 ${payload.completed}/${payload.total}`;
                } else if (ev === "done") {
                    normStats = payload;
                    if (importProgressBar) importProgressBar.value = 100;
                    if (importProgressText) importProgressText.textContent = "消费分类归一完成";
                } else if (ev === "error") {
                    throw new Error(payload);
                }
            }
        }
        return normStats;
    }

    if (importSubmitBtn) {
        importSubmitBtn.addEventListener("click", async () => {
            if (!queuedFiles.length) return;
            importSubmitBtn.disabled = true;
            if (importSummarySlot) importSummarySlot.replaceChildren();
            if (importProgressBox) importProgressBox.hidden = false;
            if (importProgressBar) importProgressBar.value = 10;
            if (importProgressText) importProgressText.textContent = "正在解析并去重导入账单…";

            const formData = new FormData();
            for (const f of queuedFiles) formData.append("files", f);
            const pwd = importPasswordInput?.value.trim();
            if (pwd) formData.append("password", pwd);

            try {
                const resp = await fetch("/api/import", {
                    method: "POST",
                    headers: { ...xhrHeaders(), "X-Subhunter-JSON": "1" },
                    body: formData,
                });
                const text = await resp.text();
                if (!resp.ok) throw new Error(errorMessage(text, resp.status));
                const data = JSON.parse(text);
                if (data.errors?.length) {
                    const errText = data.errors.join("；");
                    const hint = /password|密码/i.test(errText)
                        ? "（提示：zip 密码可在支付宝/微信「开具记录」页查看）"
                        : "";
                    window.showToast(`部分文件跳过：${errText}${hint}`, "warn", 6000);
                }
                let normStats = null;
                if (data.needs_normalize) {
                    try {
                        normStats = await runNormalizeStream();
                    } catch (normErr) {
                        window.showToast(`归一提示：${normErr.message}`, "warn");
                    }
                } else if (importProgressBar && importProgressText) {
                    importProgressBar.value = 100;
                    importProgressText.textContent = "导入完成（无新增交易）";
                }

                if (importSummarySlot) {
                    const card = document.createElement("div");
                    card.className = "import-summary-card";
                    const title = document.createElement("div");
                    title.style.fontWeight = "700";
                    title.textContent = `导入完成：新增 ${data.inserted} 笔 · 跳过 ${data.skipped} 笔${data.corrected ? ` · 修正 ${data.corrected} 笔` : ""}`;
                    card.appendChild(title);
                    if (data.date_range) {
                        const range = document.createElement("div");
                        range.className = "text-muted";
                        range.style.fontSize = "12.5px";
                        range.textContent = `账单覆盖区间：${data.date_range}`;
                        card.appendChild(range);
                    }
                    if (normStats) {
                        const nInfo = document.createElement("div");
                        nInfo.className = "text-muted";
                        nInfo.style.fontSize = "12.5px";
                        const identified = (normStats.cached_hits || 0) + (normStats.llm_new || 0);
                        nInfo.textContent = `已完成自动分类（已识别 ${identified} 项，待确认 ${normStats.unresolved || 0} 项）`;
                        card.appendChild(nInfo);
                    }
                    const actions = document.createElement("div");
                    actions.style.cssText = "display:flex;gap:8px;margin-top:10px;flex-wrap:wrap;";
                    const reviewBtn = document.createElement("button");
                    reviewBtn.type = "button";
                    reviewBtn.className = "btn btn-primary btn-sm";
                    reviewBtn.textContent = "让 AI 顾问做本月体检";
                    reviewBtn.addEventListener("click", () => {
                        window.closeImportModal();
                        if (window.openCopilot) {
                            window.openCopilot({
                                prompt: `/monthly_review 帮我做一份 ${data.latest_month || "本月"} 的月度消费体检`,
                                pageContext: data.latest_month ? { selected_month: data.latest_month } : {},
                                autoSend: true,
                            });
                        } else {
                            location.href = "/agent";
                        }
                    });
                    const closeBtn = document.createElement("button");
                    closeBtn.type = "button";
                    closeBtn.className = "btn btn-sm";
                    closeBtn.textContent = "查看消费看板";
                    closeBtn.addEventListener("click", () => window.closeImportModal());
                    actions.append(reviewBtn, closeBtn);
                    card.appendChild(actions);
                    importSummarySlot.replaceChildren(card);
                }
                window.showToast(`账单导入成功（新增 ${data.inserted} 笔）`, "ok");
                await window.refreshSpendingDashboard(data.latest_month || undefined);
            } catch (err) {
                window.showToast(`导入失败：${err.message}`, "danger", 5000);
                if (importProgressText) importProgressText.textContent = `导入失败：${err.message}`;
            } finally {
                importSubmitBtn.disabled = queuedFiles.length === 0;
            }
        });
    }

    // 页面拖拽唤起统一导入模态框
    const dropzone = document.getElementById("dropzone");
    let dragCounter = 0;
    document.addEventListener("dragenter", e => {
        if (!e.dataTransfer?.types?.includes("Files")) return;
        e.preventDefault();
        dragCounter++;
        if (dragCounter === 1 && dropzone) dropzone.classList.add("active");
    });
    document.addEventListener("dragleave", e => {
        if (!e.dataTransfer?.types?.includes("Files")) return;
        dragCounter = Math.max(0, dragCounter - 1);
        if (dragCounter === 0 && dropzone) dropzone.classList.remove("active");
    });
    document.addEventListener("dragover", e => {
        if (e.dataTransfer?.types?.includes("Files")) e.preventDefault();
    });
    document.addEventListener("drop", e => {
        if (!e.dataTransfer?.files?.length) return;
        e.preventDefault();
        dragCounter = 0;
        if (dropzone) dropzone.classList.remove("active");
        window.openImportModal(e.dataTransfer.files);
    });

    // ===== 5. 顶栏双段统一快速检索（流水商户 + 消费知识库，纯 DOM 渲染）=====
    const qsInput = document.getElementById("quick-search-input");
    const qsDropdown = document.getElementById("quick-search-dropdown");
    const kbModal = document.getElementById("kb-modal");
    const kbModalTitle = document.getElementById("kb-modal-title");
    const kbModalBody = document.getElementById("kb-modal-body");
    const kbModalCite = document.getElementById("kb-modal-cite");
    let qsTimer = null;

    function openKbModal(item) {
        if (!kbModal || !kbModalTitle || !kbModalBody || !kbModalCite) return;
        kbModalTitle.textContent = item.section || "本地知识库";
        kbModalBody.textContent = item.body || item.snippet || "";
        kbModalCite.textContent = item.citation || "";
        kbModal.hidden = false;
    }
    window.closeKbModal = () => { if (kbModal) kbModal.hidden = true; };

    async function runQuickSearch() {
        if (!qsInput || !qsDropdown) return;
        const q = qsInput.value.trim();
        if (!q) {
            qsDropdown.hidden = true;
            qsDropdown.replaceChildren();
            return;
        }
        try {
            const resp = await fetch(`/api/search/quick?q=${encodeURIComponent(q)}`);
            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
            const data = await resp.json();
            qsDropdown.replaceChildren();
            const hasMerchants = Array.isArray(data.merchants) && data.merchants.length > 0;
            const hasKb = Array.isArray(data.knowledge) && data.knowledge.length > 0;
            if (!hasMerchants && !hasKb) {
                const empty = document.createElement("div");
                empty.className = "qs-empty";
                empty.textContent = `未找到与「${q}」匹配的商户或知识库条目`;
                qsDropdown.appendChild(empty);
                qsDropdown.hidden = false;
                return;
            }
            if (hasMerchants) {
                const title = document.createElement("div");
                title.className = "qs-section-title";
                title.textContent = "账单商户";
                qsDropdown.appendChild(title);
                for (const m of data.merchants) {
                    const link = document.createElement("a");
                    link.className = "qs-item";
                    link.href = `/transactions?merchant=${encodeURIComponent(m.name)}`;
                    const left = document.createElement("div");
                    const strong = document.createElement("strong");
                    strong.textContent = m.name;
                    const meta = document.createElement("span");
                    meta.className = "text-muted";
                    meta.style.marginLeft = "6px";
                    meta.style.fontSize = "12px";
                    meta.textContent = `${m.category_label} · ${m.count} 笔`;
                    left.append(strong, meta);
                    const amt = document.createElement("span");
                    amt.className = "detail-amount";
                    amt.textContent = `¥${m.amount_yuan}`;
                    link.append(left, amt);
                    qsDropdown.appendChild(link);
                }
            }
            if (hasKb) {
                const title = document.createElement("div");
                title.className = "qs-section-title";
                title.textContent = "帮助指南";
                qsDropdown.appendChild(title);
                for (const kb of data.knowledge) {
                    const item = document.createElement("div");
                    item.className = "qs-item qs-item-kb";
                    item.setAttribute("role", "button");
                    item.tabIndex = 0;
                    const head = document.createElement("strong");
                    head.textContent = kb.section;
                    const snip = document.createElement("div");
                    snip.className = "qs-snippet";
                    snip.textContent = kb.snippet;
                    const cite = document.createElement("div");
                    cite.className = "md-citation";
                    cite.textContent = kb.citation;
                    item.append(head, snip, cite);
                    item.addEventListener("click", () => {
                        qsDropdown.hidden = true;
                        openKbModal(kb);
                    });
                    qsDropdown.appendChild(item);
                }
            }
            qsDropdown.hidden = false;
        } catch (err) {
            qsDropdown.replaceChildren();
            const eDiv = document.createElement("div");
            eDiv.className = "qs-empty";
            eDiv.textContent = `检索失败：${err.message}`;
            qsDropdown.appendChild(eDiv);
            qsDropdown.hidden = false;
        }
    }

    if (qsInput && qsDropdown) {
        qsInput.addEventListener("input", () => {
            clearTimeout(qsTimer);
            if (!qsInput.value.trim()) { qsDropdown.hidden = true; return; }
            qsTimer = setTimeout(runQuickSearch, 240);
        });
        qsInput.addEventListener("search", runQuickSearch);
        document.addEventListener("click", e => {
            if (!e.target.closest(".quick-search-wrap")) qsDropdown.hidden = true;
        });
    }

    // ===== 6. 首页消费看板交互（趋势图点击切月、Donut 联动、无刷新预算/目标/分类纠错）=====
    function bindDashboardInteractions() {
        const monthSel = document.getElementById("spending-month-selector");
        if (monthSel && !monthSel.dataset.bound) {
            monthSel.dataset.bound = "1";
            monthSel.addEventListener("change", () => {
                location.href = `/?month=${encodeURIComponent(monthSel.value)}`;
            });
        }

        // 趋势图交互：悬停 tooltip + 点击切换月份
        const trendWrap = document.getElementById("trend-wrap");
        const tooltip = document.getElementById("trend-tooltip");
        if (trendWrap && !trendWrap.dataset.bound) {
            trendWrap.dataset.bound = "1";
            const showTip = (el) => {
                if (!tooltip || !el.dataset.yuan) return;
                const m = el.dataset.month || el.dataset.label || "";
                tooltip.textContent = `${m} · ¥${el.dataset.yuan}`;
                const wrapRect = trendWrap.getBoundingClientRect();
                const elRect = el.getBoundingClientRect();
                tooltip.style.left = `${elRect.left - wrapRect.left + elRect.width / 2}px`;
                tooltip.style.top = `${elRect.top - wrapRect.top}px`;
                tooltip.hidden = false;
            };
            const hideTip = () => { if (tooltip) tooltip.hidden = true; };
            for (const node of trendWrap.querySelectorAll("[data-month]")) {
                node.addEventListener("mouseenter", () => showTip(node));
                node.addEventListener("mouseleave", hideTip);
                node.addEventListener("click", () => {
                    if (node.dataset.month) location.href = `/?month=${encodeURIComponent(node.dataset.month)}`;
                });
            }
        }

        // Donut 环形图与分类表行联动高亮
        for (const seg of document.querySelectorAll(".donut-seg[data-category]")) {
            if (seg.dataset.bound) continue;
            seg.dataset.bound = "1";
            const cat = seg.dataset.category;
            seg.addEventListener("mouseenter", () => {
                document.querySelector(`tr[data-category-row="${cat}"]`)?.classList.add("is-highlight");
            });
            seg.addEventListener("mouseleave", () => {
                document.querySelector(`tr[data-category-row="${cat}"]`)?.classList.remove("is-highlight");
            });
        }
        for (const row of document.querySelectorAll("tr[data-category-row]")) {
            if (row.dataset.bound) continue;
            row.dataset.bound = "1";
            const cat = row.dataset.categoryRow;
            row.addEventListener("mouseenter", () => {
                document.querySelector(`.donut-seg[data-category="${cat}"]`)?.classList.add("is-highlight");
            });
            row.addEventListener("mouseleave", () => {
                document.querySelector(`.donut-seg[data-category="${cat}"]`)?.classList.remove("is-highlight");
            });
        }

        // 预算表单
        const budgetForm = document.getElementById("budget-inline-form");
        const scopeType = document.getElementById("budget-scope-type");
        const scopeKey = document.getElementById("budget-scope-key");
        const budgetTemplate = document.getElementById("budget-as-template");
        const budgetMonthInput = budgetForm?.querySelector('input[name="month"]');
        if (scopeType && scopeKey && !scopeType.dataset.bound) {
            scopeType.dataset.bound = "1";
            const syncScope = () => { scopeKey.hidden = scopeType.value !== "category"; };
            scopeType.addEventListener("change", syncScope);
            syncScope();
        }
        if (budgetTemplate && budgetMonthInput && !budgetTemplate.dataset.bound) {
            budgetTemplate.dataset.bound = "1";
            budgetTemplate.addEventListener("change", () => {
                budgetMonthInput.disabled = budgetTemplate.checked;
            });
        }
        if (budgetForm && !budgetForm.dataset.bound) {
            budgetForm.dataset.bound = "1";
            budgetForm.addEventListener("submit", async e => {
                e.preventDefault();
                const msg = document.getElementById("budget-form-msg");
                const fd = new FormData(budgetForm);
                const payload = {
                    scope_type: fd.get("scope_type"),
                    scope_key: fd.get("scope_type") === "category" ? (fd.get("scope_key") || "") : "",
                    month: budgetTemplate?.checked ? "" : (fd.get("month") || ""),
                    limit_yuan: fd.get("limit_yuan"),
                };
                try {
                    const resp = await fetch("/api/budgets", {
                        method: "POST",
                        headers: jsonHeaders(),
                        body: JSON.stringify(payload),
                    });
                    const data = await resp.json();
                    if (!resp.ok) throw new Error(data.error || `保存失败 (${resp.status})`);
                    window.showToast(`已保存 ${data.budget.label}（¥${data.budget.limit_yuan}）`, "ok");
                    await window.refreshSpendingDashboard();
                } catch (err) {
                    if (msg) msg.textContent = err.message;
                    window.showToast(err.message, "danger");
                }
            });
        }

        // 删除预算按钮
        for (const btn of document.querySelectorAll(".budget-delete-btn")) {
            if (btn.dataset.bound) continue;
            btn.dataset.bound = "1";
            btn.addEventListener("click", async () => {
                const bid = btn.dataset.budgetId;
                try {
                    const resp = await fetch(`/api/budgets/${encodeURIComponent(bid)}`, {
                        method: "DELETE",
                        headers: xhrHeaders(),
                    });
                    const data = await resp.json();
                    if (!resp.ok) throw new Error(data.error || "删除失败");
                    window.showToast("预算已删除", "ok");
                    await window.refreshSpendingDashboard();
                } catch (err) {
                    window.showToast(err.message, "danger");
                }
            });
        }

        // 目标表单
        const goalForm = document.getElementById("goal-inline-form");
        if (goalForm && !goalForm.dataset.bound) {
            goalForm.dataset.bound = "1";
            goalForm.addEventListener("submit", async e => {
                e.preventDefault();
                const msg = document.getElementById("goal-form-msg");
                const fd = new FormData(goalForm);
                const payload = {
                    mode: "create",
                    title: fd.get("title"),
                    category: fd.get("category") || "",
                    month: fd.get("month") || "",
                    target_yuan: fd.get("target_yuan"),
                };
                try {
                    const resp = await fetch("/api/goals", {
                        method: "POST",
                        headers: jsonHeaders(),
                        body: JSON.stringify(payload),
                    });
                    const data = await resp.json();
                    if (!resp.ok) throw new Error(data.error || `添加失败 (${resp.status})`);
                    window.showToast(`已创建消费目标「${data.goal.title}」`, "ok");
                    await window.refreshSpendingDashboard();
                } catch (err) {
                    if (msg) msg.textContent = err.message;
                    window.showToast(err.message, "danger");
                }
            });
        }

        // 目标状态快捷更新（已达成 / 放弃）
        for (const btn of document.querySelectorAll(".goal-status-btn")) {
            if (btn.dataset.bound) continue;
            btn.dataset.bound = "1";
            btn.addEventListener("click", async () => {
                const gid = Number(btn.dataset.goalId);
                const nextStatus = btn.dataset.status;
                try {
                    const resp = await fetch("/api/goals", {
                        method: "POST",
                        headers: jsonHeaders(),
                        body: JSON.stringify({ mode: "update", goal_id: gid, status: nextStatus }),
                    });
                    const data = await resp.json();
                    if (!resp.ok) throw new Error(data.error || "更新失败");
                    window.showToast("消费目标状态已更新", "ok");
                    await window.refreshSpendingDashboard();
                } catch (err) {
                    window.showToast(err.message, "danger");
                }
            });
        }

        // 卡片“问顾问”上下文联动按钮
        for (const btn of document.querySelectorAll("[data-copilot-prompt]")) {
            if (btn.dataset.bound) continue;
            btn.dataset.bound = "1";
            btn.addEventListener("click", e => {
                if (!window.openCopilot) return;
                e.preventDefault();
                const ctx = {};
                if (btn.dataset.month) ctx.selected_month = btn.dataset.month;
                if (btn.dataset.category) ctx.focus_category = btn.dataset.category;
                if (btn.dataset.merchant) ctx.focus_merchant = btn.dataset.merchant;
                if (btn.dataset.anomaly) ctx.focus_anomaly = btn.dataset.anomaly;
                window.openCopilot({
                    prompt: btn.dataset.copilotPrompt,
                    pageContext: ctx,
                    autoSend: btn.dataset.copilotAutosend !== "false",
                });
            });
        }

        bindInlineCategorySelects();
    }

    // ===== 7. 行内改分类与个人分类规则管理（激活 /api/categories/override）=====
    function bindInlineCategorySelects() {
        for (const sel of document.querySelectorAll(".inline-cat-select")) {
            if (sel.dataset.bound) continue;
            sel.dataset.bound = "1";
            sel.addEventListener("change", async () => {
                const matchKey = sel.dataset.matchKey || "";
                const category = sel.value;
                const prev = sel.dataset.prevCategory || "other";
                if (!matchKey || !category) return;
                sel.disabled = true;
                try {
                    const resp = await fetch("/api/categories/override", {
                        method: "POST",
                        headers: jsonHeaders(),
                        body: JSON.stringify({ match_key: matchKey, category }),
                    });
                    const data = await resp.json();
                    if (!resp.ok) throw new Error(data.error || "分类更新失败");
                    sel.dataset.prevCategory = category;
                    window.showToast(
                        `已将「${matchKey}」归入「${data.override.label}」，同步更新历史 ${data.updated_transactions} 笔交易`,
                        "ok",
                        4200
                    );
                    await window.refreshSpendingDashboard();
                } catch (err) {
                    sel.value = prev;
                    window.showToast(err.message, "danger");
                } finally {
                    sel.disabled = false;
                }
            });
        }
    }

    function bindTransactionsInteractions() {
        bindInlineCategorySelects();
        for (const btn of document.querySelectorAll(".override-delete-btn")) {
            if (btn.dataset.bound) continue;
            btn.dataset.bound = "1";
            btn.addEventListener("click", async () => {
                const oid = btn.dataset.overrideId;
                try {
                    const resp = await fetch(`/api/categories/override/${encodeURIComponent(oid)}`, {
                        method: "DELETE",
                        headers: xhrHeaders(),
                    });
                    const data = await resp.json();
                    if (!resp.ok) throw new Error(data.error || "删除规则失败");
                    window.showToast("分类规则已删除", "ok");
                    await window.refreshSpendingDashboard();
                } catch (err) {
                    window.showToast(err.message, "danger");
                }
            });
        }
    }

    // ===== 8. Legacy 订阅决定与审计流兼容助手（使用 Toast 提示）=====
    function readDecisionResponse(response) {
        return response.text().then(text => {
            if (!response.ok) throw new Error(errorMessage(text, response.status));
            return text;
        });
    }

    function applyDecisionResult(html, serviceId) {
        const result = new DOMParser().parseFromString(html, "text/html");
        const savings = result.getElementById("kpi-savings");
        const curSavings = document.getElementById("kpi-savings");
        if (savings && curSavings) curSavings.textContent = savings.textContent;
        const guide = result.getElementById("decision-guide");
        const guideSlot = document.getElementById("decision-guide-slot");
        if (guide && guideSlot) {
            document.getElementById("decision-guide")?.remove();
            guideSlot.replaceChildren(guide);
        }
        for (const id of ["open-decisions", "subscription-ledger"]) {
            const upd = result.getElementById(id);
            const cur = document.getElementById(id);
            if (upd && cur) cur.replaceWith(upd);
        }
        if (serviceId !== null && serviceId !== undefined) {
            document.querySelector(`[data-service-id="${serviceId}"]`)?.remove();
        }
    }

    window.toggleGuide = function toggleGuide(eventId, action, buttonEl) {
        const card = buttonEl.closest(".risk-card");
        const guideEl = card?.querySelector(".risk-card-guide");
        if (!guideEl) return;
        const isDowngrade = action === "downgrade";
        const openLabel = isDowngrade ? "收起降级方案" : "收起退订指引";
        const closedLabel = isDowngrade ? "查看降级方案" : "查看退订指引";
        if (guideEl.classList.contains("expanded")) {
            guideEl.classList.remove("expanded");
            buttonEl.textContent = closedLabel;
            return;
        }
        if (guideEl.dataset.loaded) {
            guideEl.classList.add("expanded");
            buttonEl.textContent = openLabel;
            return;
        }
        fetch(`/cards/event/${eventId}/guide?action=${encodeURIComponent(action)}`)
            .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.text(); })
            .then(html => {
                const parsed = new DOMParser().parseFromString(html, "text/html");
                guideEl.replaceChildren(...parsed.body.childNodes);
                guideEl.dataset.loaded = "true";
                guideEl.classList.add("expanded");
                buttonEl.textContent = openLabel;
            })
            .catch(err => window.showToast(`加载指引失败：${err.message}`, "danger"));
    };

    window.submitDecision = function submitDecision(serviceId, action, executed) {
        fetch("/api/decisions", {
            method: "POST",
            headers: jsonHeaders(),
            body: JSON.stringify({ service_id: serviceId, action, executed: executed === true }),
        })
            .then(readDecisionResponse)
            .then(html => { applyDecisionResult(html, serviceId); window.showToast("已记录决定", "ok"); })
            .catch(err => window.showToast(`操作失败：${err.message}`, "danger"));
    };

    window.executeDecision = function executeDecision(decisionId) {
        fetch(`/api/decisions/${decisionId}/execute`, { method: "POST", headers: xhrHeaders() })
            .then(readDecisionResponse)
            .then(html => { applyDecisionResult(html, null); window.showToast("已标记落地", "ok"); })
            .catch(err => window.showToast(`操作失败：${err.message}`, "danger"));
    };

    window.dropDecision = function dropDecision(decisionId) {
        fetch(`/api/decisions/${decisionId}/drop`, { method: "POST", headers: xhrHeaders() })
            .then(readDecisionResponse)
            .then(html => { applyDecisionResult(html, null); window.showToast("已放弃计划", "info"); })
            .catch(err => window.showToast(`操作失败：${err.message}`, "danger"));
    };

    window.refreshAuditViews = async function refreshAuditViews() {
        await window.refreshSpendingDashboard();
        const ledger = document.getElementById("subscription-ledger");
        const events = document.getElementById("audit-events");
        const path = events
            ? `/audit?severity=${encodeURIComponent(events.dataset.severity || "")}`
            : ledger ? "/" : null;
        if (!path) return;
        const resp = await fetch(path);
        if (!resp.ok) return;
        const result = new DOMParser().parseFromString(await resp.text(), "text/html");
        for (const id of ["subscription-ledger", "audit-events", "open-decisions", "cards-flow"]) {
            const cur = document.getElementById(id);
            const upd = result.getElementById(id);
            if (cur && upd) cur.replaceWith(upd);
        }
    };

    window.runAudit = async function runAudit() {
        const btn = document.getElementById("run-audit-btn");
        const status = document.getElementById("audit-status");
        const slot = document.getElementById("audit-result");
        if (!btn || !status || !slot) return;
        btn.disabled = true;
        const bar = document.getElementById("audit-progress");
        const count = document.getElementById("audit-count");
        const item = document.getElementById("audit-item");
        const showItem = document.getElementById("audit-show-item");
        if (bar) bar.value = 0;
        if (count) count.textContent = "0%";
        if (item) item.textContent = "";
        if (showItem && item) showItem.onchange = () => { item.hidden = !showItem.checked; };
        let finished = false;
        status.textContent = "启动审计…";
        try {
            const resp = await fetch("/api/audit/stream", { method: "POST", headers: xhrHeaders() });
            if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`);
            const reader = resp.body.getReader();
            const decoder = new TextDecoder();
            let buffer = "";
            for (;;) {
                const { value, done } = await reader.read();
                if (done) break;
                buffer += decoder.decode(value, { stream: true });
                let boundary;
                while ((boundary = buffer.indexOf("\n\n")) >= 0) {
                    const frame = buffer.slice(0, boundary);
                    buffer = buffer.slice(boundary + 2);
                    let event = "message";
                    const dataLines = [];
                    for (const line of frame.split("\n")) {
                        if (line.startsWith("event:")) event = line.slice(6).trim();
                        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
                    }
                    if (!dataLines.length) continue;
                    const payload = JSON.parse(dataLines.join("\n"));
                    if (event === "progress") {
                        status.textContent = payload;
                    } else if (event === "item" && bar && count && item) {
                        const ratio = payload.total ? payload.completed / payload.total : 1;
                        const pct = payload.phase === "normalize" ? Math.floor(ratio * 75)
                            : payload.phase === "knowledge" ? 75 + Math.floor(ratio * 10)
                            : payload.phase === "rules" ? 85 + Math.floor(ratio * 10) : 95;
                        bar.value = Math.max(bar.value, Math.min(99, pct));
                        count.textContent = `${bar.value}% · ${payload.completed}/${payload.total}`;
                        item.textContent = payload.item || "";
                        if (showItem) item.hidden = !showItem.checked;
                    } else if (event === "done") {
                        const parsed = new DOMParser().parseFromString(payload, "text/html");
                        slot.replaceChildren(...parsed.body.childNodes);
                        status.textContent = "审计完成。";
                        if (bar) bar.value = 100;
                        if (count) count.textContent = "100%";
                        if (item) item.textContent = "";
                        finished = true;
                    } else if (event === "error") {
                        status.textContent = payload;
                        throw new Error(payload);
                    }
                }
            }
            if (!finished) throw new Error("进度连接中断，请重新运行审计");
            await window.refreshAuditViews();
        } catch (err) {
            status.textContent = `审计失败：${err.message}`;
        } finally {
            btn.disabled = false;
        }
    };

    document.addEventListener("keydown", e => {
        if (e.key === "Escape") {
            window.closeImportModal?.();
            window.closeKbModal?.();
            window.closeCopilot?.();
        }
    });

    bindDashboardInteractions();
    bindTransactionsInteractions();
})();
