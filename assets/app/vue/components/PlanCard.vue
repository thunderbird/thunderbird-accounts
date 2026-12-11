<script setup lang="ts">
import { LoadingSkeleton } from '@thunderbirdops/services-ui';
import { formatBytes } from '@/views/DashboardView/formatters';

defineProps<{
  name: string;
  description: string;
  price: string;
  priceLoading: boolean;
}>();

const TBPRO_DEFAULT_PLAN = {
  mail_storage: 30 * 1024 ** 3,
  send_storage: 60 * 1024 ** 3,
  num_domains: '3',
  num_inboxes: '1',
  num_email_addresses: '15',
};
</script>

<template>
  <div class="plan-card">
    <div class="left">
      <h3>{{ name }}</h3>
      <p>{{ description }}</p>
      <h4>
        <loading-skeleton :is-loading="priceLoading">
          <span class="price">{{ price }}</span>
        </loading-skeleton>
        <i18n-t keypath="views.dashboard.yourCurrentSubscription.monthly" tag="span">
          <template #newLine>
            <br />
          </template>
        </i18n-t>
      </h4>
    </div>

    <ul>
      <li>
        <i18n-t keypath="components.planCard.features.mailStorage">
          <template #size>
            <strong>{{ formatBytes(TBPRO_DEFAULT_PLAN.mail_storage) }}</strong>
          </template>
        </i18n-t>
      </li>
      <li>
        <i18n-t keypath="components.planCard.features.inboxesAndAddresses">
          <template #inboxes>
            <strong>{{ TBPRO_DEFAULT_PLAN.num_inboxes }}</strong>
          </template>
          <template #addresses>
            <strong>{{ TBPRO_DEFAULT_PLAN.num_email_addresses }}</strong>
          </template>
        </i18n-t>
      </li>
      <li>
        <i18n-t keypath="components.planCard.features.customDomains">
          <template #count>
            <strong>{{ TBPRO_DEFAULT_PLAN.num_domains }}</strong>
          </template>
        </i18n-t>
      </li>
      <li>
        <i18n-t keypath="components.planCard.features.sendStorage">
          <template #size>
            <strong>{{ formatBytes(TBPRO_DEFAULT_PLAN.send_storage) }}</strong>
          </template>
        </i18n-t>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.plan-card {
  display: flex;
  flex-direction: row;
  justify-content: flex-start;
  align-items: center;
  gap: 2rem;
  padding: 1.25rem;
  border-radius: 24px;
  border: solid 1px rgba(88, 201, 255, 0.2);
  background-color: var(--colour-ti-base);

  .left {
    display: flex;
    flex-direction: column;
    justify-content: flex-start;
    align-items: stretch;
    gap: 1rem;
    padding: 1.5rem 1rem;
    border-radius: 12px;
    background-image: linear-gradient(150deg, #131c28 30%, #0b1017);
    text-align: center;
    color: #f3f9fcf3;
    max-width: 12rem;

    h3 {
      background-image: linear-gradient(137deg, #58c9ff 47%, #ddb4fe 72%);
      font-family: Metropolis;
      font-size: 1.5rem;
      font-weight: 500;
      background-clip: text;
      color: transparent;
    }

    h4 {
      font-family: 'Inter', sans-serif;
      font-size: 0.75rem;
      line-height: 1;
      letter-spacing: normal;
      display: inline-flex;
      flex-direction: row;
      justify-content: center;
      font-weight: normal;
      gap: 0.375rem;

      span {
        text-align: left;
      }

      span.price {
        white-space: nowrap;
        font-family: 'Metropolis', sans-serif;
        font-size: 1.2rem;
      }

      strong {
        font-size: 2rem;
        font-family: 'Metropolis', sans-serif;
      }
    }

    p {
      font-size: 0.875rem;
      line-height: 1.23;
    }
  }

  ul {
    flex-grow: 1;

    li {
      color: #ffffff;
      padding-block: 0.75rem;

      strong {
        font-weight: 600;
      }
    }

    li + li {
      border-block-start: 1px solid #58c9ff33;
    }
  }
}

@container (max-width: 27rem) {
  .plan-card {
    flex-direction: column;
    align-items: stretch;
    gap: 0.5rem;
    overflow-wrap: anywhere;

    .left {
      max-width: none;
    }
  }
}
</style>
