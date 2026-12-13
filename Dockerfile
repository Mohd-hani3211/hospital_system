# ====================================================
# المرحلة الأولى: Builder (مرحلة التشفير)
# ====================================================
FROM python:3.12-slim AS builder

WORKDIR /app

# تثبيت PyArmor داخل بيئة البناء
RUN pip install --no-cache-dir pyarmor

# نسخ كافة ملفات المشروع إلى المجلد العملي
COPY . /app

# تشفير كافة تطبيقات وملفات Python وتصدير الناتج المشفر لمجلد dist
RUN pyarmor gen -r -O dist licensing  Servicing

# ====================================================
# المرحلة الثانية: Production (البيئة النهائية)
# ====================================================
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# نسخ وتثبيت المكتبات
COPY requirements.txt .
RUN pip install --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# 1. نسخ كافة ملفات المشروع أولاً (لتضمين التطبيقات غير المشفرة)
COPY . /app

# 2. دمج ونقل كل مخرجات التشفير من dist فوق مجلد /app
COPY --from=builder /app/dist/ /app/

EXPOSE 8000

CMD ["gunicorn", "--bind", "0.0.0.0:8000", "Servicing.wsgi:application"]