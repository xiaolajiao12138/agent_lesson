import { defineStore } from 'pinia';
import { api } from '../api';
import type {
  MemoryCreateInput,
  MemoryUpdateInput,
  User,
  UserMemoryItem,
} from '../types';

const ownerKeyOf = (user: User | null) =>
  user ? JSON.stringify([user.tenant_id, user.id]) : '';

export const useMemoryStore = defineStore('memory', {
  state: () => ({
    owner: '',
    generation: 0,
    loaded: false,
    loading: false,
    saving: false,
    errorText: '',
    memoryEnabled: true,
    items: [] as UserMemoryItem[],
  }),
  actions: {
    clear() {
      const nextGen = this.generation + 1;
      this.$reset();
      this.generation = nextGen;
    },
    ensureUser(user: User | null) {
      const nextOwner = ownerKeyOf(user);
      if (this.owner !== nextOwner) {
        this.clear();
        this.owner = nextOwner;
      }
      return nextOwner;
    },
    async load(user: User | null) {
      const currentOwner = this.ensureUser(user);
      if (!currentOwner) return;
      const gen = ++this.generation;
      this.loading = true;
      this.errorText = '';
      try {
        const res = await api.memories();
        if (gen !== this.generation || this.owner !== currentOwner) return;
        this.memoryEnabled = res.memory_enabled;
        this.items = res.items;
        this.loaded = true;
      } catch (error) {
        if (gen !== this.generation || this.owner !== currentOwner) return;
        this.errorText = error instanceof Error ? error.message : '加载长期记忆失败，请重试';
        throw error;
      } finally {
        if (gen === this.generation) this.loading = false;
      }
    },
    async toggleEnabled(user: User | null, enabled: boolean) {
      const currentOwner = this.ensureUser(user);
      if (!currentOwner) return;
      const gen = this.generation;
      this.saving = true;
      try {
        const res = await api.updateMemorySetting({ memory_enabled: enabled });
        if (gen === this.generation && this.owner === currentOwner) {
          this.memoryEnabled = res.memory_enabled;
        }
        return res;
      } finally {
        if (gen === this.generation) this.saving = false;
      }
    },
    async createOrUpsert(user: User | null, input: MemoryCreateInput) {
      const currentOwner = this.ensureUser(user);
      if (!currentOwner) return null;
      const gen = this.generation;
      this.saving = true;
      try {
        const saved = await api.createMemory(input);
        if (gen === this.generation && this.owner === currentOwner) {
          const rest = this.items.filter(item => item.id !== saved.id && item.memory_key !== saved.memory_key);
          this.items = [saved, ...rest];
        }
        return saved;
      } finally {
        if (gen === this.generation) this.saving = false;
      }
    },
    async updateItem(user: User | null, id: string, input: MemoryUpdateInput) {
      const currentOwner = this.ensureUser(user);
      if (!currentOwner) return null;
      const gen = this.generation;
      this.saving = true;
      try {
        const updated = await api.updateMemory(id, input);
        if (gen === this.generation && this.owner === currentOwner) {
          this.items = [updated, ...this.items.filter(item => item.id !== id)];
        }
        return updated;
      } finally {
        if (gen === this.generation) this.saving = false;
      }
    },
    async removeItem(user: User | null, id: string) {
      const currentOwner = this.ensureUser(user);
      if (!currentOwner) return;
      const gen = this.generation;
      this.saving = true;
      try {
        await api.deleteMemory(id);
        if (gen === this.generation && this.owner === currentOwner) {
          this.items = this.items.filter(item => item.id !== id);
        }
      } finally {
        if (gen === this.generation) this.saving = false;
      }
    },
    async clearAll(user: User | null) {
      const currentOwner = this.ensureUser(user);
      if (!currentOwner) return 0;
      const gen = this.generation;
      this.saving = true;
      try {
        const res = await api.clearMemories(true);
        if (gen === this.generation && this.owner === currentOwner) {
          this.items = [];
        }
        return res.deleted_count;
      } finally {
        if (gen === this.generation) this.saving = false;
      }
    },
  },
});
