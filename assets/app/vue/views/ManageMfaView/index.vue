<script setup lang="ts">
import { useI18n } from 'vue-i18n';
import { computed } from 'vue';
import { VisualDivider } from '@thunderbirdops/services-ui';
import NeedSupportCard from '@/components/NeedSupportCard.vue';
import AuthenticationMethods from './components/AuthenticationMethods.vue';

const { t } = useI18n();

const supportLinks = computed(() => [
  { label: t('views.manageMfa.supportLinks.setUp'), link: '#' },
  { label: t('views.manageMfa.supportLinks.recoverAccess'), link: '#' },
  { label: t('views.manageMfa.supportLinks.manageMethods'), link: '#' },
  { label: t('views.manageMfa.supportLinks.backupCodes'), link: '#' },
]);
</script>

<script lang="ts">
export default {
  name: 'ManageMfaView',
};
</script>

<template>
  <div class="manage-mfa-view">
    <div class="manage-mfa-view-left-column">
      <h2>{{ t('views.manageMfa.multiFactorAuthentication') }}</h2>
  
      <p>
        {{ t('views.manageMfa.multiFactorAuthenticationDescription') }}
        <a v-if="false" href="#">{{ t('views.manageMfa.multiFactorAuthenticationLearnMore') }}</a>
      </p>

      <authentication-methods />
    </div>

    <div v-if="false">
      <visual-divider type="vertical" class="hidden-sm" />

      <div class="manage-mfa-view-right-column">
        <need-support-card :support-links="supportLinks" />
      </div>
    </div>
  </div>
</template>

<style scoped>
.manage-mfa-view {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 1rem;

  .manage-mfa-view-left-column {
    h2 {
      font-family: metropolis;
      font-size: 1.5rem;
      font-weight: 500;
      color: var(--colour-ti-highlight);
      margin-block-end: 1rem;
    }

    p {
      line-height: 1.32;
      color: var(--colour-ti-base);
      margin-block-end: 2rem;

      a {
        color: var(--colour-ti-highlight);
      }
    }
  }

  .manage-mfa-view-right-column {
    max-width: 345px;
  }
}


@media (min-width: 1024px) {
  .hidden-sm {
    display: block;
  }

  .divider {
    align-self: stretch;
    height: auto;
  }

  .manage-mfa-view {
    flex-direction: row;
    gap: 2rem;

    .manage-mfa-view-left-column {
      max-width: 567px;
    }
  }
}
</style>
