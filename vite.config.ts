import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
export default defineConfig({
  base: '/',
  plugins: [react()],
  server: {
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:18085',
        changeOrigin: true,
        headers: {
          'X-WiNS-Authenticated-User': 'maintenance_admin',
          'X-WiNS-Display-Name': 'maintenance_admin',
          'X-WiNS-Roles': 'maintenance_admin,agro,engenharia,logistica,saude,empresa360,comercial,relatorios',
          'X-WiNS-Internal-Secret': '8oefe4IsON7p7oBBJmF1srIZ6Tr1v17FEmb5XFLjaHw',
          'X-WiNS-Auth-Mode': 'maintenance'
        }
      }
    }
  },
  preview: {
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:18085',
        changeOrigin: true,
        headers: {
          'X-WiNS-Authenticated-User': 'maintenance_admin',
          'X-WiNS-Display-Name': 'maintenance_admin',
          'X-WiNS-Roles': 'maintenance_admin,agro,engenharia,logistica,saude,empresa360,comercial,relatorios',
          'X-WiNS-Internal-Secret': '8oefe4IsON7p7oBBJmF1srIZ6Tr1v17FEmb5XFLjaHw',
          'X-WiNS-Auth-Mode': 'maintenance'
        }
      }
    }
  },
  test: {
    globals: true,
    environment: 'jsdom',
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks: (id: string) => {
          if (id.includes('keycloak-js')) return 'vendor-keycloak'
          if (id.includes('leaflet') || id.includes('react-leaflet')) return 'vendor-leaflet'
        },
      },
    },
  },
})
