import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useIframeStore } from "@/stores/iframeStore";
import { useAgentStore } from "@/stores/agentStore";
import { useAgentConfig } from "./useAgentConfig";

const mocks = vi.hoisted(() => ({
  api: {
    getAgentRunningConfig: vi.fn(),
    getAgentLanguage: vi.fn(),
    getUserTimezone: vi.fn(),
    updateAgentRunningConfig: vi.fn(),
  },
  message: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
  t: (key: string) => key,
}));
vi.mock("@/api", () => ({ default: mocks.api }));
vi.mock("@/hooks/useAppMessage", () => ({
  useAppMessage: () => ({ message: mocks.message }),
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: mocks.t }) }));
beforeEach(() => {
  vi.clearAllMocks();
  useIframeStore.setState({ userId: "alice", source: "bank", manager: false });
  useAgentStore.setState({ selectedAgent: "default" });
  mocks.api.getAgentRunningConfig.mockResolvedValue({});
  mocks.api.getAgentLanguage.mockResolvedValue({ language: "zh" });
  mocks.api.getUserTimezone.mockResolvedValue({ timezone: "Asia/Shanghai" });
});
afterEach(cleanup);

it("梦境配置保存成功但同步未受理，保留保存事实并传出失败请求号", async () => {
  const submission = {
    submission_status: "failed",
    request_id: "save-1",
    error_code: "system_sync_not_submitted",
  };
  mocks.api.updateAgentRunningConfig.mockResolvedValue({
    scheduler_sync: submission,
  });
  const { result } = renderHook(useAgentConfig);
  await waitFor(() => expect(result.current.loading).toBe(false));
  expect(mocks.api.getAgentLanguage).not.toHaveBeenCalled();
  expect(mocks.api.getUserTimezone).not.toHaveBeenCalled();
  await act(async () => result.current.handleSave());
  expect(result.current.syncSubmission).toEqual(submission);
  expect(mocks.message.success).not.toHaveBeenCalled();
  expect(mocks.message.warning).toHaveBeenCalledWith(
    expect.stringContaining("配置已保存"),
  );
  expect(
    mocks.api.updateAgentRunningConfig.mock.calls[0][0],
  ).not.toHaveProperty("scheduler_sync");
});

it("受理成功也只提示已受理，不宣称平台已同步", async () => {
  mocks.api.updateAgentRunningConfig.mockResolvedValue({
    scheduler_sync: { submission_status: "accepted", request_id: "save-2" },
  });
  const { result } = renderHook(useAgentConfig);
  await waitFor(() => expect(result.current.loading).toBe(false));
  await act(async () => result.current.handleSave());
  expect(mocks.message.success).toHaveBeenCalledWith(
    "配置已保存，平台同步已受理",
  );
  expect(result.current.syncSubmission?.request_id).toBe("save-2");
});

it("保存运行配置时不提交旧的智能体上下文长度", async () => {
  mocks.api.getAgentRunningConfig.mockResolvedValue({
    max_input_length: 64_000,
    max_iters: 100,
  });
  mocks.api.updateAgentRunningConfig.mockResolvedValue({
    scheduler_sync: { submission_status: "accepted", request_id: "save-3" },
  });
  const { result } = renderHook(useAgentConfig);
  await waitFor(() => expect(result.current.loading).toBe(false));

  await act(async () => result.current.handleSave());

  expect(mocks.api.updateAgentRunningConfig).toHaveBeenCalledWith(
    expect.not.objectContaining({ max_input_length: expect.anything() }),
  );
});

it("忽略旧响应中的记忆后端并从运行配置更新请求中省略该字段", async () => {
  mocks.api.getAgentRunningConfig.mockResolvedValue({
    max_iters: 100,
    memory_manager_backend: "remelight",
  });
  mocks.api.updateAgentRunningConfig.mockResolvedValue({
    scheduler_sync: {
      submission_status: "accepted",
      request_id: "save-memory",
    },
  });
  const { result } = renderHook(useAgentConfig);
  await waitFor(() => expect(result.current.loading).toBe(false));

  await act(async () => result.current.handleSave());

  expect(mocks.api.updateAgentRunningConfig).toHaveBeenCalledTimes(1);
  expect(
    mocks.api.updateAgentRunningConfig.mock.calls[0][0],
  ).not.toHaveProperty("memory_manager_backend");
});

it("加载并保存后台预热开关，旧配置缺少开关时按关闭处理", async () => {
  mocks.api.getAgentRunningConfig
    .mockResolvedValueOnce({
      context_compact: { context_compact_enabled: true },
    })
    .mockResolvedValueOnce({
      context_compact: {
        context_compact_enabled: true,
        async_compaction_enabled: true,
      },
    })
    .mockResolvedValueOnce({
      context_compact: { context_compact_enabled: true },
    });
  mocks.api.updateAgentRunningConfig.mockResolvedValue({});
  const { result } = renderHook(useAgentConfig);
  const field = ["context_compact", "async_compaction_enabled"];

  await waitFor(() => expect(result.current.loading).toBe(false));
  expect(result.current.form.getFieldValue(field)).toBe(false);

  await act(async () => result.current.fetchConfig());
  expect(result.current.form.getFieldValue(field)).toBe(true);
  vi.spyOn(result.current.form, "validateFields").mockImplementation(async () =>
    result.current.form.getFieldsValue(true),
  );
  await act(async () => result.current.handleSave());
  expect(mocks.api.updateAgentRunningConfig).toHaveBeenCalledWith({
    context_compact: {
      context_compact_enabled: true,
      async_compaction_enabled: true,
    },
  });

  await act(async () => result.current.fetchConfig());
  expect(result.current.form.getFieldValue(field)).toBe(false);
});

it("验证失败时暴露首个错误字段路径供页面打开对应编辑抽屉", async () => {
  const { result } = renderHook(useAgentConfig);
  await waitFor(() => expect(result.current.loading).toBe(false));
  vi.spyOn(result.current.form, "validateFields").mockRejectedValue({
    errorFields: [
      {
        name: ["context_compact", "memory_compact_ratio"],
        errors: ["required"],
      },
    ],
  });

  await act(async () => result.current.handleSave());

  expect(result.current.validationTarget).toEqual([
    "context_compact",
    "memory_compact_ratio",
  ]);
  expect(mocks.api.updateAgentRunningConfig).not.toHaveBeenCalled();
});

it("运行配置保存失败后保留当前表单草稿", async () => {
  mocks.api.updateAgentRunningConfig.mockRejectedValue(
    new Error("temporarily unavailable"),
  );
  const { result } = renderHook(useAgentConfig);
  await waitFor(() => expect(result.current.loading).toBe(false));
  act(() => result.current.form.setFieldsValue({ max_iters: 23 }));

  await act(async () => result.current.handleSave());

  expect(result.current.form.getFieldsValue(true)).toMatchObject({
    max_iters: 23,
  });
  expect(mocks.message.error).toHaveBeenCalledWith("temporarily unavailable");
});

it("来源切换后旧保存响应不能覆盖新来源回执或显示旧成功提示", async () => {
  let finish!: (value: unknown) => void;
  mocks.api.updateAgentRunningConfig.mockImplementation(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  const { result } = renderHook(useAgentConfig);
  await waitFor(() => expect(result.current.loading).toBe(false));
  let saving!: Promise<void>;
  act(() => {
    saving = result.current.handleSave();
  });
  await waitFor(() =>
    expect(mocks.api.updateAgentRunningConfig).toHaveBeenCalled(),
  );
  act(() => useIframeStore.setState({ source: "other" }));
  await act(async () => {
    finish({
      scheduler_sync: {
        submission_status: "accepted",
        request_id: "old-source",
      },
    });
    await saving;
  });
  expect(result.current.syncContext.source_id).toBe("other");
  expect(result.current.syncSubmission).toBeUndefined();
  expect(mocks.message.success).not.toHaveBeenCalled();
});

it.each(["reload", "scope change"])(
  "clears the validation target on %s",
  async (reason) => {
    const { result } = renderHook(useAgentConfig);
    await waitFor(() => expect(result.current.loading).toBe(false));
    vi.spyOn(result.current.form, "validateFields").mockRejectedValue({
      errorFields: [{ name: ["llm_max_retries"] }],
    });
    await act(async () => result.current.handleSave());
    expect(result.current.validationTarget).toEqual(["llm_max_retries"]);

    if (reason === "reload") {
      await act(async () => result.current.fetchConfig());
    } else {
      act(() => useIframeStore.setState({ source: "other" }));
    }
    expect(result.current.validationTarget).toBeNull();
  },
);
