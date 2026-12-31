<script setup>
import { t } from "./i18n.js";

const props = defineProps({
  page: { type: Number, required: true },
  pageSize: { type: Number, required: true },
  total: { type: Number, required: true },
});
const emit = defineEmits(["update:page", "update:pageSize"]);

function onChange(info) {
  if (info.pageSize !== props.pageSize) {
    emit("update:pageSize", info.pageSize);
    return;
  }
  if (info.current !== props.page) emit("update:page", info.current);
}
</script>

<template>
  <t-pagination
    :current="page"
    :page-size="pageSize"
    :total="total"
    :page-size-options="[20, 50, 100]"
    @change="onChange"
  >
    <template #totalContent>
      <div>{{ t("共 {total} 条", { total }) }}</div>
    </template>
  </t-pagination>
</template>
