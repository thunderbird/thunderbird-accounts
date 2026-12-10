<script setup lang="ts">
import { computed, ref } from 'vue';
import { useI18n } from 'vue-i18n';
import { NoticeBar, NoticeBarTypes, PrimaryButton, SelectInput } from '@thunderbirdops/services-ui';
import CardContainer from '@/components/CardContainer.vue';
import { setAccountLanguage } from '../api';

const COOKIE_SYNC_TIMEOUT_MS = 3_000;

const { t } = useI18n();
const savedLanguage = window._page.accountLanguage ?? '';
const selectedLanguage = ref(savedLanguage);
const saving = ref(false);
const saveFailed = ref(false);
const options = computed(() => [
  { value: '', label: t('views.dashboard.accountCard.useBrowserLanguage') },
  ...Object.entries(window._page.accountLanguageChoices ?? {}).map(([value, label]) => ({ value, label })),
]);

const save = async () => {
  if (saving.value || selectedLanguage.value === savedLanguage) return;

  saving.value = true;
  saveFailed.value = false;
  try {
    const syncUrl = await setAccountLanguage(selectedLanguage.value || null);
    if (syncUrl) {
      try {
        await fetch(syncUrl, {
          credentials: 'include',
          mode: 'no-cors',
          signal: AbortSignal.timeout(COOKIE_SYNC_TIMEOUT_MS),
        });
      } catch {
        // The language preference is already saved if cookie sync fails.
      }
    }
    window.location.reload();
  } catch {
    saveFailed.value = true;
    saving.value = false;
  }
};
</script>

<template>
  <card-container :title="t('views.dashboard.accountCard.language')">
    <form class="account-language" @submit.prevent="save">
      <div class="account-language-controls">
        <select-input
          v-model="selectedLanguage"
          name="account-language"
          :aria-label="t('views.dashboard.accountCard.language')"
          :options="options"
          :disabled="saving"
        />
        <primary-button type="submit" :disabled="saving || selectedLanguage === savedLanguage">
          {{ saving ? t('views.dashboard.accountCard.saving') : t('views.dashboard.accountCard.save') }}
        </primary-button>
      </div>
      <notice-bar v-if="saveFailed" :type="NoticeBarTypes.Critical" role="alert">
        {{ t('views.dashboard.accountCard.anErrorOccurred') }}
      </notice-bar>
    </form>
  </card-container>
</template>

<style scoped>
.account-language {
  display: grid;
  gap: 0.75rem;
}

.account-language-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: end;
  justify-content: space-between;
  column-gap: 1rem;
  row-gap: 0.5rem;
}
</style>
