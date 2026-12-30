package org.example;

import java.io.IOException;
import java.net.URL;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Collections;
import java.util.Enumeration;
import org.apache.catalina.core.StandardContext;
import org.apache.catalina.startup.Tomcat;
import org.apache.tomcat.util.scan.StandardJarScanner;
import org.springframework.boot.SpringBootConfiguration;
import org.springframework.boot.WebApplicationType;
import org.springframework.boot.builder.SpringApplicationBuilder;
import org.springframework.boot.system.ApplicationHome;
import org.springframework.boot.tomcat.TomcatWebServer;
import org.springframework.context.annotation.Bean;

@SpringBootConfiguration(proxyBeanMethods = false)
public class WarApplication {
    public static void main(String[] args) {
        // The deployed WAR, not Boot auto-configuration, owns the MVC application context.
        var context = new SpringApplicationBuilder(WarApplication.class).web(WebApplicationType.NONE).run(args);
        System.out.println("WAR listening on port " + context.getBean(TomcatWebServer.class).getPort());
    }

    @Bean(initMethod = "start", destroyMethod = "destroy")
    TomcatWebServer server() throws Exception {
        Path work = Files.createDirectories(Path.of("target", "tomcat").toAbsolutePath());
        Tomcat container = new Tomcat();
        container.setBaseDir(work.toString());
        container.getHost().setAppBase(Files.createDirectories(work.resolve("webapps")).toString());
        container.setPort(0);
        container.getConnector().setProperty("address", "127.0.0.1");
        // Deploy the packaged descriptor, listeners, filters, JSPs and Servlet initializers together.
        String archive = new ApplicationHome(WarApplication.class).getSource().getAbsolutePath();
        var app = (StandardContext) container.addWebapp("", archive);
        // The child has the exploded application's resources. Exposing the Boot launcher's
        // nested copy as well would load every classpath*:egovframework context twice.
        app.setParentClassLoader(new ClassLoader(WarApplication.class.getClassLoader()) {
            @Override
            public Enumeration<URL> getResources(String name) throws IOException {
                return name.startsWith("egovframework/") ? Collections.emptyEnumeration() : super.getResources(name);
            }
        });
        // WEB-INF/lib is already scanned by Tomcat. Do not scan it again via Boot's parent loader.
        ((StandardJarScanner) app.getJarScanner()).setScanClassPath(false);
        app.setFailCtxIfServletStartFails(true);
        return new TomcatWebServer(container);
    }
}
