{{- define "porciya-bot.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "porciya-bot.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{- define "porciya-bot.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "porciya-bot.selectorLabels" -}}
app.kubernetes.io/name: {{ include "porciya-bot.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "porciya-bot.labels" -}}
helm.sh/chart: {{ include "porciya-bot.chart" . }}
{{ include "porciya-bot.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "porciya-bot.image" -}}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) }}
{{- end }}

{{- define "porciya-bot.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "porciya-bot.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{- define "porciya-bot.secretName" -}}
{{- default (include "porciya-bot.fullname" .) .Values.existingSecret }}
{{- end }}

{{- define "porciya-bot.dataClaimName" -}}
{{- default (printf "%s-data" (include "porciya-bot.fullname" .)) .Values.persistence.existingClaim }}
{{- end }}

{{- define "porciya-bot.backupClaimName" -}}
{{- default (printf "%s-backup" (include "porciya-bot.fullname" .)) .Values.backup.pvc.existingClaim }}
{{- end }}

{{- define "porciya-bot.storageClass" -}}
{{- if .storageClass }}
{{- if eq "-" .storageClass }}
storageClassName: ""
{{- else }}
storageClassName: {{ .storageClass | quote }}
{{- end }}
{{- end }}
{{- end }}
