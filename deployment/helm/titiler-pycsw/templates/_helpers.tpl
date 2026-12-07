{{/*
Expand the name of the chart.
*/}}
{{- define "titiler-pycsw.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Fully qualified app name, truncated to the 63 characters some name fields allow.
*/}}
{{- define "titiler-pycsw.fullname" -}}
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

{{- define "titiler-pycsw.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "titiler-pycsw.labels" -}}
helm.sh/chart: {{ include "titiler-pycsw.chart" . }}
{{ include "titiler-pycsw.selectorLabels" . }}
app.kubernetes.io/version: {{ .Values.image.tag | default .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "titiler-pycsw.selectorLabels" -}}
app.kubernetes.io/name: {{ include "titiler-pycsw.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "titiler-pycsw.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "titiler-pycsw.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{- define "titiler-pycsw.image" -}}
{{- printf "%s:%s" .Values.image.repository (.Values.image.tag | default .Chart.AppVersion | toString) }}
{{- end }}

{{/*
One ConfigMap `data` entry (indented two spaces, on its own line), left out when
the value is null or "" so the application default applies.
Usage: {{- include "titiler-pycsw.envEntry" (list "NAME" .value) }}
*/}}
{{- define "titiler-pycsw.envEntry" -}}
{{- $name := index . 0 }}
{{- $value := index . 1 }}
{{- if and (not (kindIs "invalid" $value)) (ne (toString $value) "") }}
{{ printf "  %s: %s" $name ($value | toString | quote) }}
{{- end }}
{{- end }}
