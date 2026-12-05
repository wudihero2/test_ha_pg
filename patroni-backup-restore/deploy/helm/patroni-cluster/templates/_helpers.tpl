{{- define "patroni.name" -}}
{{- $n := default .Release.Name .Values.clusterName -}}
{{- if not (regexMatch "^[a-z]([-a-z0-9]*[a-z0-9])?$" $n) -}}
{{- fail (printf "clusterName %q must be a DNS label (lowercase letters, digits, '-')" $n) -}}
{{- end -}}
{{- $n | trunc 40 -}}
{{- end -}}

{{/* the labels pitr-console and Patroni select on: never change them on a running cluster */}}
{{- define "patroni.selectorLabels" -}}
application: patroni
cluster-name: {{ include "patroni.name" . }}
{{- end -}}

{{- define "patroni.labels" -}}
{{ include "patroni.selectorLabels" . }}
app.kubernetes.io/name: patroni
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "patroni.pgSecret" -}}
{{ default (include "patroni.name" .) .Values.postgres.existingSecret }}
{{- end -}}

{{- define "patroni.repoSecret" -}}
{{ default (printf "%s-pgbackrest" (include "patroni.name" .)) .Values.pgbackrest.repo.s3.existingSecret }}
{{- end -}}

{{/* a value from the existing Secret, else the given one, else a new random one */}}
{{- define "patroni.keep" -}}
{{- $old := lookup "v1" "Secret" .ctx.Release.Namespace .secret -}}
{{- if .value -}}{{ .value }}
{{- else if and $old $old.data (hasKey $old.data .key) -}}{{ index $old.data .key | b64dec }}
{{- else -}}{{ randAlphaNum 24 }}
{{- end -}}
{{- end -}}
