const sampleSchema = {
  tables: [
    {
      name: "orders",
      comment: "订单表",
      columns: [
        { name: "order_id", type: "bigint" },
        { name: "user_id", type: "bigint" },
        { name: "channel", type: "varchar" },
        { name: "status", type: "varchar" },
        { name: "pay_amount", type: "numeric" },
        { name: "created_at", type: "timestamp" },
        { name: "paid_at", type: "timestamp" }
      ]
    },
    {
      name: "users",
      comment: "用户表",
      columns: [
        { name: "user_id", type: "bigint" },
        { name: "province", type: "varchar" }
      ]
    }
  ],
  relations: [
    {
      left_table: "orders",
      left_column: "user_id",
      right_table: "users",
      right_column: "user_id",
      type: "explicit"
    }
  ]
};

const sampleConstraints = {
  safe_mode: true,
  read_only: true,
  max_rows: 1000,
  default_timezone: "Asia/Shanghai",
  allow_cte: true,
  need_alternatives: true
};

const $ = (id) => document.getElementById(id);

function initTabs() {
  const tabs = document.querySelectorAll(".tab");
  const panels = {
    sql: $("panel-sql"),
    formula: $("panel-formula"),
    policy: $("panel-policy")
  };

  tabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      tabs.forEach((x) => x.classList.remove("active"));
      tab.classList.add("active");
      Object.values(panels).forEach((p) => p.classList.remove("active"));
      panels[tab.dataset.tab].classList.add("active");
    });
  });
}

async function checkHealth() {
  const target = $("healthStatus");
  try {
    const res = await fetch("/health");
    const body = await res.json();
    target.textContent = body.status === "ok" ? "服务状态: 正常" : "服务状态: 异常";
  } catch (e) {
    target.textContent = "服务状态: 无法连接";
  }
}

function initSQLForm() {
  $("schemaInput").value = JSON.stringify(sampleSchema, null, 2);
  $("constraintsInput").value = JSON.stringify(sampleConstraints, null, 2);

  function buildPayload() {
    return {
      request_id: `web_${Date.now()}`,
      user_query: $("userQuery").value,
      dialect: $("dialect").value,
      schema: JSON.parse($("schemaInput").value),
      constraints: JSON.parse($("constraintsInput").value)
    };
  }

  $("generateBtn").addEventListener("click", async () => {
    const output = $("sqlResult");
    output.textContent = "请求中...";
    try {
      const payload = buildPayload();
      const res = await fetch("/v1/sql/generate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });

      const data = await res.json();
      output.textContent = JSON.stringify(data, null, 2);
    } catch (err) {
      output.textContent = `请求失败: ${String(err)}`;
    }
  });

  $("analyzeBtn").addEventListener("click", async () => {
    const output = $("sqlResult");
    output.textContent = "AI 分析中...";
    try {
      const payload = {
        ...buildPayload(),
        analysis_goal: "解释 SQL 逻辑、口径和风险，并给出下一步建议"
      };
      const res = await fetch("/v1/analysis/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      output.textContent = JSON.stringify(data, null, 2);
    } catch (err) {
      output.textContent = `分析失败: ${String(err)}`;
    }
  });
}

function fillFormulaForm(item) {
  $("metricKey").value = item.metric_key || "";
  $("metricName").value = item.metric_name || "";
  $("metricNumerator").value = item.numerator || "";
  $("metricDenominator").value = item.denominator || "1";
  $("metricExpression").value = item.expression || "";
  $("metricDesc").value = item.description || "";
  $("metricUnit").value = item.unit || "";
  $("metricTags").value = (item.tags || []).join(",");
}

async function loadFormulas() {
  const container = $("formulaList");
  container.textContent = "加载中...";
  try {
    const res = await fetch("/v1/metrics/formulas");
    const data = await res.json();
    container.innerHTML = "";

    if (!Array.isArray(data) || data.length === 0) {
      container.textContent = "暂无公式";
      return;
    }

    data.forEach((item) => {
      const el = document.createElement("div");
      el.className = "formula-item";
      el.innerHTML = `
        <div class="k">${item.metric_key} · ${item.metric_name}</div>
        <div class="line">分子: ${item.numerator}</div>
        <div class="line">分母: ${item.denominator}</div>
        <div class="line">表达式: ${item.expression || "-"}</div>
        <div class="line">标签: ${(item.tags || []).join(", ") || "-"}</div>
        <div class="actions">
          <button class="btn ghost btn-edit">编辑</button>
          <button class="btn danger btn-del">删除</button>
        </div>
      `;

      el.querySelector(".btn-edit").addEventListener("click", () => fillFormulaForm(item));
      el.querySelector(".btn-del").addEventListener("click", async () => {
        if (!confirm(`确认删除 ${item.metric_key} ?`)) return;
        await fetch(`/v1/metrics/formulas/${encodeURIComponent(item.metric_key)}`, { method: "DELETE" });
        await loadFormulas();
      });

      container.appendChild(el);
    });
  } catch (e) {
    container.textContent = `加载失败: ${String(e)}`;
  }
}

function initFormulaPanel() {
  $("reloadFormulaBtn").addEventListener("click", loadFormulas);
  $("upsertFormulaBtn").addEventListener("click", async () => {
    const payload = {
      metric_key: $("metricKey").value.trim(),
      metric_name: $("metricName").value.trim(),
      numerator: $("metricNumerator").value.trim(),
      denominator: $("metricDenominator").value.trim() || "1",
      expression: $("metricExpression").value.trim(),
      description: $("metricDesc").value.trim(),
      unit: $("metricUnit").value.trim(),
      tags: $("metricTags").value
        .split(",")
        .map((x) => x.trim())
        .filter(Boolean)
    };

    if (!payload.metric_key || !payload.metric_name || !payload.numerator) {
      alert("metric_key、metric_name、numerator 不能为空");
      return;
    }

    const res = await fetch("/v1/metrics/formulas", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });

    if (!res.ok) {
      alert("保存失败");
      return;
    }

    await loadFormulas();
  });
}

async function loadPolicy() {
  const res = await fetch("/v1/security/policy");
  const data = await res.json();
  $("policyInput").value = JSON.stringify(data, null, 2);
}

function initPolicyPanel() {
  $("loadPolicyBtn").addEventListener("click", async () => {
    try {
      await loadPolicy();
      $("policyResult").textContent = "策略已加载";
    } catch (e) {
      $("policyResult").textContent = `加载失败: ${String(e)}`;
    }
  });

  $("savePolicyBtn").addEventListener("click", async () => {
    try {
      const payload = JSON.parse($("policyInput").value);
      const res = await fetch("/v1/security/policy", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      const body = await res.json();
      if (!res.ok) {
        $("policyResult").textContent = `保存失败: ${JSON.stringify(body, null, 2)}`;
        return;
      }
      $("policyResult").textContent = "保存成功";
      $("policyInput").value = JSON.stringify(body, null, 2);
    } catch (e) {
      $("policyResult").textContent = `保存失败: ${String(e)}`;
    }
  });

  $("resetPolicyBtn").addEventListener("click", async () => {
    if (!confirm("确认重置为默认安全策略？")) return;
    const res = await fetch("/v1/security/policy/reset", { method: "POST" });
    const body = await res.json();
    $("policyInput").value = JSON.stringify(body, null, 2);
    $("policyResult").textContent = "已重置为默认策略";
  });
}

async function init() {
  initTabs();
  initSQLForm();
  initFormulaPanel();
  initPolicyPanel();
  await checkHealth();
  await loadFormulas();
  await loadPolicy();
}

init();
