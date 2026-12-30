"""Check component contributions, which are not independently executable projects."""
from pathlib import Path
import os
from subprocess import run
from zipfile import ZipFile


def servlet_upload(text):
    # Keep the mobile wizard's uploadFiles entry point. The classic project only uses downloads.
    text = text[:text.index('import org.apache.commons.fileupload.')] + text[text.index('import org.slf4j.'):]
    start = text.index('// Check that we have a file upload request')
    end = text.index('return list;', start)
    return text[:start] + '''String type = request.getContentType();
        if (type == null || !type.split(";", 2)[0].trim().equalsIgnoreCase("multipart/form-data")) {
            throw new IOException("Expected multipart/form-data");
        }
        for (var part : request.getParts()) {
            String submitted = part.getSubmittedFileName();
            if (submitted == null || submitted.isBlank()) continue;
            if (maxFileSize >= 0 && part.getSize() > maxFileSize) {
                throw new IOException("File exceeds configured size");
            }
            var vo = new EgovFormBasedFileVo();
            vo.setFileName(new File(submitted.replace('\\\\', '/')).getName());
            vo.setContentType(part.getContentType());
            vo.setServerSubPath(getTodayString());
            vo.setPhysicalName(java.util.UUID.randomUUID().toString());
            File dir = new File(EgovWebUtil.filePathBlackList(where), vo.getServerSubPath());
            try (InputStream stream = part.getInputStream()) {
                vo.setSize(saveFile(stream, new File(dir, vo.getPhysicalName())));
            }
            list.add(vo);
        }
        ''' + text[end:]


def verify_components(project, eclipse, maven):
    # The classic wizard merges overlapping features into one application.
    # Compare Java inputs before migration and verify that each class was compiled.
    examples = eclipse / 'egovframework.dev.imp.commngt/examples'
    common = eclipse / 'egovframework.dev.imp.ide/examples/egovframe-template-common-components.zip'
    classes = project / 'target/classes'
    fragments = sorted(examples.glob('*.Wizard.zip'))
    if not fragments:
        raise ValueError('No classic wizard inputs')
    checked = set()
    with ZipFile(common) as reference:
        for fragment in fragments:
            with ZipFile(fragment) as archive:
                for name in archive.namelist():
                    if not name.endswith('.java'):
                        continue
                    if archive.read(name) != reference.read(name):
                        raise ValueError(f'{fragment.name}: distinct Java source {name}')
                    target = classes / Path(name).relative_to('src/main/java').with_suffix('.class')
                    if not target.is_file():
                        raise ValueError(f'Missing compiled wizard class: {target}')
                    checked.add(name)
    print(f'Classic wizard: {len(fragments)} fragments, {len(checked)} shared Java sources')

    # The older mobile fragment supplies its own classes. Compile them separately
    # against the generated WAR, without overwriting its application or user data.
    mobile = eclipse / 'egovframework.mdev.imp.commngt/examples/egovframework.mbl.com.cmm.Wizard.4.3.0.zip'
    root = project / 'target/mobile-wizard'
    sources = []
    with ZipFile(mobile) as archive:
        for name in archive.namelist():
            if not name.endswith('.java'):
                continue
            path = root / name
            if path.stem in ('EgovComCrossSiteHndlr', 'EgovMultipartResolver', 'EgovMultiPartEmail'):
                # The old taglib, CommonsMultipartResolver and JavaMail implementations were retired.
                sources.append(project / name)
            else:
                text = archive.read(name).decode('utf-8')
                if path.stem == 'EgovFormBasedFileUtil':
                    text = servlet_upload(text)
                text = (text.replace('javax.annotation.', 'jakarta.annotation.')
                        .replace('javax.servlet.', 'jakarta.servlet.')
                        .replace('rte.fdl.cryptography.', 'rte.fdl.crypto.')
                        .replace('commons.mail.EmailAttachment;', 'commons.mail2.jakarta.EmailAttachment;')
                        .replace('servlet.handler.HandlerInterceptorAdapter', 'servlet.HandlerInterceptor')
                        .replace('extends HandlerInterceptorAdapter', 'implements HandlerInterceptor'))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding='utf-8')
                sources.append(path)
    cp = root / 'classpath'
    run([*maven, 'dependency:build-classpath', f'-Dmdep.outputFile={cp}'], cwd=project, check=True)
    run(['javac', '--release', '17', '-encoding', 'UTF-8', '-proc:none', '-d', root / 'classes',
         '-classpath', os.pathsep.join([str(classes), cp.read_text().strip()]), *sources], check=True)
    print(f'Mobile wizard: compiled {len(sources)} Java sources')
