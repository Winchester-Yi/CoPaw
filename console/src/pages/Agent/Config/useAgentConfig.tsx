import { useState, useEffect, useCallback } from "react";
import { Form } from "@agentscope-ai/design";
import { useTranslation } from "react-i18next";
import api from "../../../api";
import type { AgentsRunningConfig } from "../../../api/types";
import { useAppMessage } from "../../../hooks/useAppMessage";
import { getUserId } from "../../../utils/identity";
import { useIframeStore } from "../../../stores/iframeStore";
import { getCurrentCronContext, useCronContext } from "@/hooks/useCronContext";
import type { SystemSyncSubmission } from "@/api/types/systemCron";

export function useAgentConfig() {
  const { t } = useTranslation();
  const { message } = useAppMessage();
  const syncContext = useCronContext();
  const scopeKey = JSON.stringify(syncContext);
  const [syncReceipt, setSyncReceipt] = useState<{
    scope: string;
    value: SystemSyncSubmission;
  } | null>(null);
  const [form] = Form.useForm();
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [validationError, setValidationError] = useState<{
    scope: string;
    field: Array<string | number>;
  } | null>(null);
  const clearValidationTarget = useCallback(() => setValidationError(null), []);

  const fetchConfig = useCallback(async () => {
    clearValidationTarget();
    setLoading(true);
    setSaving(false);
    setError(null);
    try {
      const config = await api.getAgentRunningConfig();
      if (JSON.stringify(getCurrentCronContext()) !== scopeKey) return;
      const editableConfig = {
        ...config,
        context_compact: {
          ...config.context_compact,
          async_compaction_enabled:
            config.context_compact?.async_compaction_enabled ?? false,
        },
      };
      delete (editableConfig as Record<string, unknown>).max_input_length;
      delete (editableConfig as Record<string, unknown>).memory_manager_backend;
      form.setFieldsValue(editableConfig);
    } catch (err) {
      if (JSON.stringify(getCurrentCronContext()) !== scopeKey) return;
      const errMsg =
        err instanceof Error ? err.message : t("agentConfig.loadFailed");
      setError(errMsg);
    } finally {
      if (JSON.stringify(getCurrentCronContext()) === scopeKey)
        setLoading(false);
    }
  }, [clearValidationTarget, form, t, scopeKey]);

  useEffect(() => {
    fetchConfig();
  }, [fetchConfig]);

  const handleSave = useCallback(async () => {
    try {
      const values = await form.validateFields();
      delete (values as Record<string, unknown>).max_input_length;
      delete (values as Record<string, unknown>).memory_manager_backend;
      clearValidationTarget();
      setSaving(true);
      const saved = await api.updateAgentRunningConfig(
        values as AgentsRunningConfig,
      );
      if (JSON.stringify(getCurrentCronContext()) !== scopeKey) return;
      const submission = saved?.scheduler_sync ?? {
        submission_status: "failed" as const,
        error_code: "system_sync_receipt_unavailable",
      };
      setSyncReceipt({ scope: scopeKey, value: submission });
      if (submission.submission_status === "accepted")
        message.success("配置已保存，平台同步已受理");
      else message.warning?.("配置已保存，但平台同步未受理，请查看同步状态");
    } catch (err) {
      if (JSON.stringify(getCurrentCronContext()) !== scopeKey) return;
      if (err !== null && typeof err === "object" && "errorFields" in err) {
        const errorFields = (
          err as {
            errorFields?: Array<{ name?: Array<string | number> }>;
          }
        ).errorFields;
        const firstField = errorFields?.[0]?.name;
        if (firstField?.length)
          setValidationError({ scope: scopeKey, field: firstField });
        return;
      }
      const errMsg =
        err instanceof Error ? err.message : t("agentConfig.saveFailed");
      message.error(errMsg);
    } finally {
      if (JSON.stringify(getCurrentCronContext()) === scopeKey)
        setSaving(false);
    }
  }, [clearValidationTarget, form, t, scopeKey, message]);

  // 分发相关状态
  const [distributeModalOpen, setDistributeModalOpen] = useState(false);
  const [currentConfigGroup, setCurrentConfigGroup] = useState("");
  const [currentConfigGroupLabel, setCurrentConfigGroupLabel] = useState("");
  const currentTenantId = getUserId();
  const { manager } = useIframeStore();

  const openDistributeModal = useCallback(
    (configGroup: string, label: string) => {
      setCurrentConfigGroup(configGroup);
      setCurrentConfigGroupLabel(label);
      setDistributeModalOpen(true);
    },
    [],
  );

  const closeDistributeModal = useCallback(() => {
    setDistributeModalOpen(false);
    setCurrentConfigGroup("");
    setCurrentConfigGroupLabel("");
  }, []);

  const canDistribute = manager || currentTenantId === "default";

  return {
    syncContext,
    validationTarget:
      validationError?.scope === scopeKey ? validationError.field : null,
    clearValidationTarget,
    syncSubmission:
      syncReceipt?.scope === scopeKey ? syncReceipt.value : undefined,
    form,
    loading,
    saving,
    error,
    fetchConfig,
    handleSave,
    distributeModalOpen,
    currentConfigGroup,
    currentConfigGroupLabel,
    openDistributeModal,
    closeDistributeModal,
    canDistribute,
  };
}
