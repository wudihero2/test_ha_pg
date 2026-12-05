{{- define "pitr-console.fullname" -}}
{{- if .Values.fullnameOverride -}}{{ .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else if contains .Chart.Name .Release.Name -}}{{ .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else -}}{{ printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" }}
{{- end -}}
{{- end -}}

{{- define "pitr-console.selectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "pitr-console.labels" -}}
{{ include "pitr-console.selectorLabels" . }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "pitr-console.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}{{ default (include "pitr-console.fullname" .) .Values.serviceAccount.name }}
{{- else -}}{{ default "default" .Values.serviceAccount.name }}
{{- end -}}
{{- end -}}

{{- define "pitr-console.targetNamespace" -}}
{{ default .Release.Namespace .Values.targetNamespace }}
{{- end -}}

{{- define "pitr-console.secretName" -}}
{{ default (include "pitr-console.fullname" .) .Values.existingSecret }}
{{- end -}}

{{- define "pitr-console.usersSecretName" -}}
{{ default (printf "%s-users" (include "pitr-console.fullname" .)) .Values.usersExistingSecret }}
{{- end -}}
