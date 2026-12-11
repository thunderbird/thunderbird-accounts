<script setup lang="ts">
import { ref, onMounted, computed, useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { useRoute } from 'vue-router';
import { PrimaryButton } from '@thunderbirdops/services-ui';
import { defaultLocale } from '@/utils';
import {
  getCurrentLegalDocs,
  acceptLegalDocs,
  declineLegalDocs,
  type LegalDocMeta,
} from './api';
import { LEGAL_DOCUMENT_TYPES } from './types';

const { t } = useI18n();
const route = useRoute();

const declineButtonLabel = window._page?.hasActiveSubscription ? t('views.tosPrivacy.declineAfterPayment') : t('views.tosPrivacy.declineButton');

const tosSelectedTab = ref<LEGAL_DOCUMENT_TYPES>(LEGAL_DOCUMENT_TYPES.TOS);
const loading = ref(true);
const accepting = ref(false);
const declining = ref(false);
const error = ref<string | null>(null);

const tosDoc = ref<LegalDocMeta | null>(null);
const privacyDoc = ref<LegalDocMeta | null>(null);
const tosContent = ref('');
const privacyContent = ref('');
const legalContentContainer = useTemplateRef<HTMLElement>('legalContentContainer');

const renderedTosHtml = computed(() => tosContent.value);

const renderedPrivacyHtml = computed(() => privacyContent.value);

const sourceContext = computed(() => {
  return (route.query.source as string) || 'accounts-dashboard';
});

/**
 * Normal browser behavior scrolls the page and not the inner v-html rendered content
 * So we need to intercept this and scroll to the inner anchor section instead.
 */
function handleLegalContentClick(event: MouseEvent) {
  const clickedElement = event.target as HTMLElement | null;
  const link = clickedElement?.closest('a');

  if (!link) {
    return;
  }

  const href = link.getAttribute('href');
  if (!href?.startsWith('#') || href.length === 1) {
    return;
  }

  const container = legalContentContainer.value;
  if (!container) {
    return;
  }

  const targetId = decodeURIComponent(href.slice(1));
  const anchorTarget = container.querySelector(`#${CSS.escape(targetId)}`) as HTMLElement | null;
  if (!anchorTarget) {
    return;
  }

  event.preventDefault();

  const containerRect = container.getBoundingClientRect();
  const targetRect = anchorTarget.getBoundingClientRect();
  const top = container.scrollTop + targetRect.top - containerRect.top - 8;
  const prefersReducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  container.scrollTo({ top, behavior: prefersReducedMotion ? 'auto' : 'smooth' });
  history.replaceState(null, '', `#${targetId}`);
}

async function handleAccept() {
  accepting.value = true;
  error.value = '';
  try {
    await acceptLegalDocs(sourceContext.value);

    // Forcing page reload to re-serve the page with the
    // updated need_tos_acceptance flag value
    window.location.href = '/';
  } catch (e) {
    error.value = t('views.tosPrivacy.errorAccepting');
  } finally {
    accepting.value = false;
  }
}

async function handleDecline() {
  declining.value = true;
  error.value = '';
  try {
    const { redirect_url } = await declineLegalDocs(sourceContext.value);
    window.location.href = redirect_url;
  } catch (e) {
    error.value = t('views.tosPrivacy.errorDeclining');
    declining.value = false;
  }
}

onMounted(async () => {
  try {
    const locale = defaultLocale();
    const { documents } = await getCurrentLegalDocs(locale);

    for (const doc of documents) {
      if (doc.document_type === LEGAL_DOCUMENT_TYPES.TOS) {
        tosDoc.value = doc;
        tosContent.value = doc.content;
      } else if (doc.document_type === LEGAL_DOCUMENT_TYPES.PRIVACY) {
        privacyDoc.value = doc;
        privacyContent.value = doc.content;
      }
    }
  } catch (e) {
    error.value = t('views.tosPrivacy.errorLoading');
  } finally {
    loading.value = false;
  }
});
</script>

<script lang="ts">
export default {
  name: 'TosPrivacyView',
};
</script>

<template>
  <h1>{{ t('views.tosPrivacy.title') }}</h1>
  <p class="description">{{ t('views.tosPrivacy.description') }}</p>

  <div v-if="error" class="error-message">{{ error }}</div>

  <div v-if="loading" class="loading">{{ t('views.tosPrivacy.loading') }}</div>

  <template v-else>
    <div class="tabs">
      <button
        :class="{ 'active': tosSelectedTab === LEGAL_DOCUMENT_TYPES.TOS }"
        class="tab"
        @click="tosSelectedTab = LEGAL_DOCUMENT_TYPES.TOS"
      >
        {{ t('views.tosPrivacy.tosTab') }}
      </button>
      <button
        :class="{ 'active': tosSelectedTab === LEGAL_DOCUMENT_TYPES.PRIVACY }"
        class="tab"
        @click="tosSelectedTab = LEGAL_DOCUMENT_TYPES.PRIVACY"
      >
        {{ t('views.tosPrivacy.privacyTab') }}
      </button>
    </div>

    <div class="content-container">
      <div ref="legalContentContainer" class="content legal-content" @click="handleLegalContentClick">
        <div
          v-if="tosSelectedTab === LEGAL_DOCUMENT_TYPES.TOS"
          v-html="renderedTosHtml"
        />
        <div
          v-else
          v-html="renderedPrivacyHtml"
        />
      </div>

      <p class="acknowledgment">{{ t('views.tosPrivacy.acknowledgment') }}</p>

      <div class="buttons">
        <primary-button outline :disabled="declining" @click="handleDecline">
          {{ declineButtonLabel }}
        </primary-button>
        <primary-button :disabled="accepting" @click="handleAccept">
          {{ t('views.tosPrivacy.acceptButton') }}
        </primary-button>
      </div>

      <i18n-t keypath="views.tosPrivacy.questionsToSupport" tag="p" class="questions-to-support">
        <template #supportLink>
          <router-link to="/contact">
            {{ t('views.tosPrivacy.contactSupport') }}
          </router-link>
        </template>
      </i18n-t>
    </div>
  </template>
</template>

<style scoped>
h1 {
  font-family: metropolis;
  font-size: 2.25rem;
  font-weight: 300;
  color: var(--colour-ti-highlight);
  margin-block: 1.25rem 1rem;
}

.description {
  font-size: 1.25rem;
  margin-block-end: 2rem;
}

.error-message {
  color: var(--colour-critical-default, #d32f2f);
  padding: 0.75rem 1rem;
  margin-block-end: 1rem;
  border-radius: 0.5rem;
  background-color: var(--colour-critical-soft, #fdecea);
}

.loading {
  text-align: center;
  padding: 3rem;
  color: var(--colour-ti-base);
}

.tabs {
  display: flex;

  .tab {
    cursor: pointer;
    width: 100%;
    border: none;
    border-block-end: 2px solid transparent;
    padding-block: 1rem;
    text-align: center;
    background-color: var(--colour-surface-lower);

    &.active {
      border-block-end-color: var(--colour-primary-default);
      background-color: var(--colour-surface-base);
    }
  }
}

.content-container {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 2rem;
  padding: 2rem 1.5rem 1.5rem 1.5rem;
  background-color: var(--colour-surface-base);
  border-end-start-radius: 1rem;
  border-end-end-radius: 1rem;

  .content {
    width: 100%;
    max-height: 28rem;
    overflow-y: auto;
    padding: 1rem 2rem 1rem 0;
  }

  .acknowledgment {
    font-size: 0.875rem;
    color: var(--colour-ti-base);
  }

  .buttons {
    display: flex;
    flex-wrap: wrap;
    justify-content: center;
    gap: 1rem;

    @media (max-width: 36rem) {
      flex-direction: column;
      width: 100%;
    }
  }

  .questions-to-support {
    font-size: 0.875rem;

    a {
      color: var(--colour-primary-default);
    }
  }
}

/* Styles for the rendered markdown content */
.legal-content :deep(h1) {
  font-size: 1.5rem;
  font-weight: 400;
  color: var(--colour-ti-highlight);
  margin-block: 0 1.5rem;
}

.legal-content :deep(h2) {
  font-size: 1.25rem;
  font-weight: 600;
  color: var(--colour-ti-secondary);
  margin-block: 1.5rem 0.75rem;
}

.legal-content :deep(h3) {
  font-size: 1rem;
  font-weight: 600;
  color: var(--colour-ti-secondary);
  margin-block: 1rem 0.5rem;
}

.legal-content :deep(p) {
  margin-block: 0.5rem;
  color: var(--colour-ti-secondary);
  line-height: 1.32;
}

.legal-content :deep(ul),
.legal-content :deep(ol) {
  padding-inline-start: 1.5rem;
  color: var(--colour-ti-secondary);
  margin-block: 0.5rem;
}

.legal-content :deep(li) {
  margin-block: 0.25rem;
  color: var(--colour-ti-secondary);
  line-height: 1.6;
}

.legal-content :deep(strong) {
  font-weight: 600;
  color: var(--colour-ti-secondary);
}

.legal-content :deep(a) {
  color: var(--colour-ti-highlight);
}
</style>
