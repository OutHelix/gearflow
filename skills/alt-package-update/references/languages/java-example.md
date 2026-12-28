# Пример initial build для Maven

Ориентируйся на структуру `altlinux/foo.spec`. Имя, ссылки и исходники в
примере условные. Используй `jpackage-default` и базовые BuildRequires,
а недостающие зависимости проекта добавляй по завершённому логу сборки.
Подбирай состав RPM по целевому пакету.

```spec
Name:           foo
Version:        1.0.0
Release:        alt1

Summary:        Example Maven library
License:        Apache-2.0
Group:          Development/Java
URL:            https://github.com/example-org/foo
VCS:            https://github.com/example-org/foo

Source0:        %name-%version.tar

Patch0:         0001-Decode-text-as-UTF-8.patch

BuildRequires(pre):  rpm-macros-java
BuildRequires:  jpackage-default
BuildRequires:  maven-local

BuildArch:      noarch

%description
Foo is an example Java library for decoding text.

%javadoc_package

%prep
%setup

%autopatch -p1

%pom_remove_plugin :maven-enforcer-plugin
%pom_remove_plugin :maven-source-plugin

%build
%mvn_build

%install
%mvn_install

%files -f .mfiles
%doc LICENSE README.md

%changelog
* Fri Nov 06 2026 Evgeniy Serov <scala@altlinux.org> 1.0.0-alt1
- Initial build for Sisyphus.
```

Положи патч в `altlinux/0001-Decode-text-as-UTF-8.patch`. Если `.gear/rules` ещё не
копирует патчи из `altlinux/`, добавь `copy: altlinux/0001-Decode-text-as-UTF-8.patch`.

```diff
--- a/src/main/java/org/example/foo/Foo.java
+++ b/src/main/java/org/example/foo/Foo.java
@@ -1,7 +1,9 @@
 package org.example.foo;
 
+import java.nio.charset.StandardCharsets;
+
 public final class Foo {
     public static String decode(byte[] bytes) {
-        return new String(bytes);
+        return new String(bytes, StandardCharsets.UTF_8);
     }
 }
```
