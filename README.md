# Logística y Distribución Nacional · Planta Minalba (RP06)

Tablero web interactivo en tiempo real (**Flask + SSE + SQLite / PostgreSQL Supabase + Render**) homologado con el sistema de diseño oficial de **Empresas Polar / Planta Minalba**.

## Funcionalidades Principales
- **Sinóptico Animado de Rutas**: Flujo vivo de camiones (**Gandola** / **Kodiak**) saliendo desde Planta Minalba (RP06) hacia cada Centro de Acopio (CA) y Centro Logístico (CL), con cambio de estado en tiempo real (`En Ruta`, `Programado`, `Entregado`).
- **Carga Única Bidireccional con Excel**:
  - **Subir Excel / CSV**: Lee directamente el archivo definitivo de los viernes sin limpiar filas vacías ni borrar columnas.
  - **Exportar Excel (.xlsx)**: Genera un libro de 4 hojas homologado (`Base`, `Resumen Viajes`, `Resumen SKU`, `Matriz Centro x SKU`).
- **Cuadre Exacto de Pedidos Multiposición**: Agrupa automáticamente múltiples SKUs bajo un mismo número de pedido como **1 viaje único**.
- **Acumulado Ejercicio Fiscal 2027**: Histórico semana a semana con ranking de rotación por SKU, volumen por destino y tablas dinámicas de validación.
- **Catálogo Código ↔ Nombre de Centros**: Editable en línea o importable desde el *Reporte de Abastecimiento*.

## Ejecución Local
```powershell
pip install -r requirements.txt
python app.py
```
Abrir en el navegador: `http://localhost:5050` (o ejecutar `iniciar_tablero.bat`).

## Despliegue en Render + Supabase
1. Crear base de datos PostgreSQL en [Supabase](https://supabase.com) y copiar la cadena `DATABASE_URL`.
2. Conectar el repositorio en Render (`New + -> Blueprint` usando `render.yaml`).
3. Configurar la variable de entorno `DATABASE_URL` en Render.
