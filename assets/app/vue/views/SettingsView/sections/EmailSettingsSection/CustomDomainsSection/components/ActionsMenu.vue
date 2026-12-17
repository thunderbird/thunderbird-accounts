<script setup lang="ts">
import { computed, ref, onMounted, onBeforeUnmount } from 'vue';
import { useI18n } from 'vue-i18n';
import { PhDotsThreeVertical } from '@phosphor-icons/vue';
import { useRouter } from 'vue-router';
import { WAFFLE_FLAG } from '@/types';
import { isWaffleFlagActive } from '@/utils';

// Types
import { DOMAIN_STATUS } from '../types';
import type { DNSRecord, DomainVerificationResult, StaleDNSRecord } from '../types';

// API
import { verifyDomain } from '../api'

const props = defineProps<{
  domain: {
    name: string;
    status: string;
    setupIncomplete?: boolean;
    emailsCount?: number;
  };
}>();

const emit = defineEmits<{
  'custom-domain-delete': [domainName: string];
  'custom-domain-verified': [customDomain: { name: string, status: DOMAIN_STATUS }];
  'custom-domain-error': [error: string];
  'custom-domain-view-dns-records': [domainName: string];
  'custom-domain-verification-result': [result: DomainVerificationResult];
}>();

const showMenu = ref(false);
const menuRef = ref<HTMLElement | null>(null);

const { t } = useI18n();
const router = useRouter();
const isCustomDomainsRevampActive = isWaffleFlagActive(WAFFLE_FLAG.CUSTOM_DOMAINS_REVAMP);
const isSetupIncomplete = computed(() => isCustomDomainsRevampActive && Boolean(props.domain.setupIncomplete));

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
  // With the revamp enabled, verification (and re-verification) runs in the background and the
  // custom domains view takes over: a failed domain explains what to fix, anything else queues a new
  // verification and shows its summary
  if (isCustomDomainsRevampActive) {
    showMenu.value = false;

    if (props.domain.status === DOMAIN_STATUS.FAILED) {
      await router.push({ path: '/custom-domains', state: { verificationResultsDomain: props.domain.name } });
      return;
    }

    try {
      const data = await verifyDomain(props.domain.name);

      if (data.code === 'mail_backend_unavailable') {
        emit('custom-domain-error', t('views.mail.sections.customDomains.mailBackendUnavailable'));
      } else if (!data.success) {
        emit('custom-domain-error', data.error);
      } else {
        await router.push({ path: '/custom-domains', state: { verificationQueuedDomain: props.domain.name } });
      }
    } catch (error) {
      emit('custom-domain-error', error instanceof Error ? error.message : String(error));
    }
    return;
  }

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

    emitVerificationResult(data);

    if (data.success) {
      emit('custom-domain-verified', { name: props.domain.name, status: DOMAIN_STATUS.VERIFIED });
    } else {
      emit('custom-domain-verified', { name: props.domain.name, status: DOMAIN_STATUS.FAILED });
    }
  } catch (error) {
    emit('custom-domain-error', error instanceof Error ? error.message : String(error));
  }

  showMenu.value = false;
};

const handleDelete = () => {
  showMenu.value = false;
  emit('custom-domain-delete', props.domain.name);
};

const handleClickOutside = (event: MouseEvent) => {
  if (menuRef.value && !menuRef.value.contains(event.target as Node)) {
    showMenu.value = false;
  }
};

const handleContinueSetup = async () => {
  showMenu.value = false;
  await router.push({ path: '/custom-domains', state: { continueSetupDomain: props.domain.name } });
};

const handleViewDnsRecords = async () => {
  // With the revamp enabled, the records are part of the verification results
  if (isCustomDomainsRevampActive) {
    showMenu.value = false;
    await router.push({ path: '/custom-domains', state: { verificationResultsDomain: props.domain.name } });
    return;
  }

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
      <button v-if="isSetupIncomplete" @click="handleContinueSetup">
        {{ t('views.mail.sections.customDomains.continueSetup') }}
      </button>
      <template v-else>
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
      </template>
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
    font-family: metropolis, sans-serif;
    font-size: 0.875rem;
    cursor: pointer;

    &:hover {
      background: rgba(255, 255, 255, 0.06);
    }
  }
}
</style>
