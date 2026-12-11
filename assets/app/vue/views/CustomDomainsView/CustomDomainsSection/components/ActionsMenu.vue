<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount } from 'vue';
import { useI18n } from 'vue-i18n';
import { getApiErrorMessage } from '@/composables/useFetch';
import { PhDotsThreeVertical } from '@phosphor-icons/vue';

// Types
import { DOMAIN_STATUS } from '../types';
import type { DNSRecord, DomainVerificationResult, StaleDNSRecord } from '../types';

// API
import { verifyDomain, removeCustomDomain } from '../api'

const props = defineProps<{
  domain: {
    name: string;
    status: string;
    emailsCount?: number;
  };
}>();

const emit = defineEmits<{
  'custom-domain-removed': [domainName: string];
  'custom-domain-verified': [customDomain: { name: string, status: DOMAIN_STATUS }];
  'custom-domain-error': [error: string];
  'custom-domain-verification-queued': [];
  'custom-domain-view-dns-records': [domainName: string];
  'custom-domain-verification-result': [result: DomainVerificationResult];
}>();

const showMenu = ref(false);
const menuRef = ref<HTMLElement | null>(null);

const { t } = useI18n();

const toggleMenu = () => {
  showMenu.value = !showMenu.value;
};

const emitVerificationResult = (data: {
  critical_errors?: string[];
  warnings?: string[];
  dns_records?: DNSRecord[];
  stale_dns_records?: StaleDNSRecord[];
}) => {
  emit('custom-domain-verification-result', {
    domainName: props.domain.name,
    criticalErrors: data.critical_errors ?? [],
    warnings: data.warnings ?? [],
    dnsRecords: data.dns_records ?? [],
    staleDnsRecords: data.stale_dns_records ?? [],
  });
};

const handleRetry = async () => {
  try {
    const data = await verifyDomain(props.domain.name);

    // Another verification of this domain is still running; its result is the one to show.
    if (data.code === 'verification_in_progress') {
      return;
    }

    // Transient mail-backend outage: surface the error notice and don't touch the
    // domain's verification state (don't apply results or mark it FAILED).
    if (data.code === 'mail_backend_unavailable') {
      emit('custom-domain-error', t('views.mail.sections.customDomains.mailBackendUnavailable'));
      showMenu.value = false;
      return;
    }

    if (data.queued) {
      emit('custom-domain-verified', { name: props.domain.name, status: DOMAIN_STATUS.PENDING });
      emit('custom-domain-verification-queued');
      showMenu.value = false;
      return;
    }

    emitVerificationResult(data);

    if (data.success) {
      emit('custom-domain-verified', { name: props.domain.name, status: DOMAIN_STATUS.VERIFIED });
    } else {
      if (data.error) emit('custom-domain-error', data.error);
      emit('custom-domain-verified', { name: props.domain.name, status: DOMAIN_STATUS.FAILED });
    }
  } catch (error) {
    emit('custom-domain-error', getApiErrorMessage(error, t('views.error.fallbackError')));
  }

  showMenu.value = false;
};

const handleDelete = async () => {
  try {
    const data = await removeCustomDomain(props.domain.name);
    if (data.success) {
      emit('custom-domain-removed', props.domain.name);
      showMenu.value = false;
    } else {
      emit('custom-domain-error', data.error || t('views.error.fallbackError'));
    }
  } catch (error) {
    emit('custom-domain-error', getApiErrorMessage(error, t('views.error.fallbackError')));
  }
};

const handleClickOutside = (event: MouseEvent) => {
  if (menuRef.value && !menuRef.value.contains(event.target as Node)) {
    showMenu.value = false;
  }
};

const handleViewDnsRecords = () => {
  emit('custom-domain-view-dns-records', props.domain.name);
  showMenu.value = false;
};

onMounted(() => {
  document.addEventListener('click', handleClickOutside);
});

onBeforeUnmount(() => {
  document.removeEventListener('click', handleClickOutside);
});
</script>

<template>
  <div class="actions-menu" ref="menuRef">
    <button class="kebab-menu-button" @click="toggleMenu" :aria-label="t('views.mail.sections.customDomains.domainActions')">
      <ph-dots-three-vertical size="20" aria-hidden="true" />
    </button>

    <div v-if="showMenu" class="dropdown">
      <button @click="handleViewDnsRecords">
        {{ t('views.mail.sections.customDomains.viewDnsRecords') }}
      </button>
      <button @click="handleRetry">
        <template v-if="props.domain.status !== DOMAIN_STATUS.VERIFIED">
          {{ t('views.mail.sections.customDomains.verify') }}
        </template>
        <template v-else>
          {{ t('views.mail.sections.customDomains.reVerify') }}
        </template>
      </button>
      <button @click="handleDelete">{{ t('views.mail.sections.customDomains.delete') }}</button>
    </div>
  </div>
</template>

<style scoped>
.actions-menu {
  position: relative;
  display: inline-block;
}

.kebab-menu-button {
  background: none;
  border: none;
  padding: 0;
  margin: 0;
  color: inherit;
  cursor: pointer;
}

.dropdown {
  position: absolute;
  right: 0;
  margin-top: 0.5rem;
  background: var(--colour-ti-base);
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 0.5rem;
  box-shadow: 0 0.5rem 1.5rem rgba(0, 0, 0, 0.2);
  padding: 0.5rem 0;
  min-width: 170px;
  z-index: 10;

  button {
    display: block;
    width: 100%;
    background: none;
    border: none;
    color: white;
    text-align: left;
    padding: 1rem 1.5rem;
    font-family: metropolis;
    font-size: 0.875rem;
    cursor: pointer;

    &:hover {
      background: rgba(255, 255, 255, 0.06);
    }
  }
}
</style>
